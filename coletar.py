"""Coleta diária da MP Group. Uma fonte com falha não derruba as outras: o erro vai para "avisos"."""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).parent
CFG = json.loads((RAIZ / "config.json").read_text(encoding="utf-8"))
NICHO, REC = CFG["nicho"], CFG["recomendacoes"]
DADOS = RAIZ / "dados"
BRT = timezone(timedelta(hours=-3))
AGORA = datetime.now(BRT)
HOJE = AGORA.date().isoformat()
LIMITE = (AGORA - timedelta(days=CFG["dias"])).date().isoformat()
APIFY = os.environ.get("APIFY_TOKEN", "").strip()
YT_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
avisos = []


def pedir(url, corpo=None, cabecalhos=None, espera=60):
    dados = json.dumps(corpo).encode() if corpo is not None else None
    cab = {"User-Agent": "coleta-diaria", "Content-Type": "application/json", **(cabecalhos or {})}
    with urllib.request.urlopen(urllib.request.Request(url, dados, cab), timeout=espera) as r:
        return json.load(r)


def falhou(fonte, erro):
    # Este registro é público: nada de chave nem de URL completa.
    motivo = ""
    if hasattr(erro, "read"):
        try:
            e = json.loads(erro.read())["error"]
            motivo = f"{e.get('type') or e.get('status') or ''} {e.get('message') or ''}"
            motivo += " " + " ".join(d["reason"] for d in e.get("details", []) if "reason" in d)
            for chave in (APIFY, YT_KEY):
                motivo = motivo.replace(chave, "***") if chave else motivo
            motivo = re.sub(r"https?://\S+|\d{9,}", "...", motivo)[:260]
        except Exception:
            pass
    aviso = f"{fonte}: {type(erro).__name__} {getattr(erro, 'code', '')} {motivo}".strip()
    if aviso not in avisos:
        avisos.append(aviso)


def dia(ts):
    return datetime.fromtimestamp(ts, BRT).date().isoformat() if ts else None


def item(plataforma, titulo, canal, views, comentarios, data, link, **extra):
    texto = " ".join((titulo or "").split())
    return {"plataforma": plataforma, "titulo": texto[:220], "_texto": texto, "canal": canal, "visualizacoes": views,
            "comentarios": comentarios, "data": data, "link": link, **extra}


# ---------- YouTube (yt-dlp) ----------
def busca_youtube(termo, filtro, n=12):
    url = "https://www.youtube.com/results?" + urllib.parse.urlencode({"search_query": termo, "sp": filtro})
    p = subprocess.run([sys.executable, "-m", "yt_dlp", "--flat-playlist", "-j", "--playlist-end", str(n),
                        "--extractor-args", "youtubetab:approximate_date", url],
                       capture_output=True, text=True, encoding="utf-8", timeout=90)
    if p.returncode and not p.stdout:
        raise RuntimeError
    achados = []
    for linha in p.stdout.splitlines():
        d = json.loads(linha)
        if len(d.get("id") or "") == 11:
            achados.append(item("YouTube", d.get("title"), d.get("channel"), d.get("view_count"), None,
                                dia(d.get("timestamp")), "https://www.youtube.com/watch?v=" + d["id"],
                                data_aproximada=True, duracao_s=d.get("duration")))
    return achados


def youtube(termos):
    # Filtros da própria busca: vídeos desta semana, por relevância e por visualizações.
    tarefas = [(t, f) for t in termos for f in ("EgQIAxAB", "CAMSBAgDEAE=")]

    def uma(t):
        try:
            return busca_youtube(*t)
        except Exception as e:
            falhou(f"YouTube '{t[0]}'", e)
            return []

    with ThreadPoolExecutor(4) as ex:
        return unicos(v for lista in ex.map(uma, tarefas) for v in lista)


def completar_youtube(itens):
    """Com a chave gratuita da API oficial: comentários e data exata."""
    alvo = {i["link"][-11:]: i for i in itens if i["plataforma"] == "YouTube"}
    if not alvo:
        return
    if not YT_KEY:
        avisos.append("YouTube sem comentários e com data aproximada: falta o segredo YOUTUBE_API_KEY")
        return
    ids = list(alvo)
    for i in range(0, len(ids), 50):
        try:
            q = urllib.parse.urlencode({"part": "snippet,statistics", "id": ",".join(ids[i:i + 50])})
            for v in pedir("https://www.googleapis.com/youtube/v3/videos?" + q, None,
                           {"X-Goog-Api-Key": YT_KEY})["items"]:
                s, a = v["statistics"], alvo[v["id"]]
                quando = datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))
                a.update(visualizacoes=int(s.get("viewCount", 0)), data=dia(quando.timestamp()),
                         comentarios=int(s["commentCount"]) if "commentCount" in s else None, data_aproximada=False)
        except Exception as e:
            falhou("API do YouTube", e)


# ---------- Apify (Instagram e TikTok) ----------
def rodar_apify(ator, entrada, maximo, teto):
    cab = {"Authorization": "Bearer " + APIFY}
    q = urllib.parse.urlencode({"maxItems": maximo, "maxTotalChargeUsd": teto, "timeout": 420})
    run = pedir(f"https://api.apify.com/v2/acts/{ator}/runs?{q}", entrada, cab)["data"]
    fim = time.time() + 480
    while run["status"] in ("READY", "RUNNING") and time.time() < fim:
        run = pedir(f"https://api.apify.com/v2/actor-runs/{run['id']}?waitForFinish=30", None, cab)["data"]
    if run["status"] != "SUCCEEDED":
        avisos.append(f"Apify {ator}: terminou como {run['status']}")
    time.sleep(12)  # o custo final demora alguns segundos para aparecer
    custo = pedir(f"https://api.apify.com/v2/actor-runs/{run['id']}", None, cab)["data"].get("usageTotalUsd") or 0
    return pedir(f"https://api.apify.com/v2/datasets/{run['defaultDatasetId']}/items?clean=1", None, cab), custo


def gasto_do_mes():
    return pedir("https://api.apify.com/v2/users/me/limits", None,
                 {"Authorization": "Bearer " + APIFY})["data"]["current"]["monthlyUsageUsd"]


def rodizio(lista, n):
    inicio = AGORA.date().toordinal() * n
    return [lista[(inicio + k) % len(lista)] for k in range(min(n, len(lista)))]


def itens_instagram(brutos):
    return [item("Instagram", d.get("caption"), d.get("ownerUsername"),
                 d.get("videoPlayCount") or d.get("videoViewCount"), d.get("commentsCount"),
                 dia(datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()),
                 d["url"], curtidas=d.get("likesCount"))
            for d in brutos if d.get("url") and d.get("timestamp")]


def instagram():
    perfis, n = NICHO["instagram_perfis"], NICHO["instagram_resultados_por_perfil"]
    brutos, custo = rodar_apify("apify~instagram-scraper", {
        "directUrls": [f"https://www.instagram.com/{p}/" for p in perfis], "resultsType": "reels", "resultsLimit": n,
        "onlyPostsNewerThan": f"{CFG['dias']} days"}, n * len(perfis), CFG["teto_dolar_por_dia"]["instagram"])
    return itens_instagram(brutos), custo


def instagram_hashtags():
    # O ator dos perfis devolve hashtag vazia; este é o próprio para isso. "posts" = publicações em alta.
    tags, n = rodizio(NICHO["instagram_hashtags"], NICHO["instagram_hashtags_por_dia"]), NICHO["instagram_resultados_por_hashtag"]
    brutos, custo = rodar_apify("apify~instagram-hashtag-scraper", {
        "hashtags": tags, "resultsType": "posts", "resultsLimit": n}, n * len(tags),
        CFG["teto_dolar_por_dia"]["instagram_hashtags"])
    return itens_instagram(brutos), custo


def tiktok():
    termos, n = rodizio(NICHO["tiktok"], NICHO["tiktok_por_dia"]), NICHO["tiktok_videos_por_busca"]
    brutos, custo = rodar_apify("clockworks~tiktok-scraper", {
        "searchQueries": termos, "searchSection": "/video", "resultsPerPage": n,
        "videoSearchDateFilter": "PAST_WEEK"}, n * len(termos), CFG["teto_dolar_por_dia"]["tiktok"])
    return [item("TikTok", d.get("text"), (d.get("authorMeta") or {}).get("name"), d.get("playCount"),
                 d.get("commentCount"), dia(d.get("createTime")), d["webVideoUrl"], curtidas=d.get("diggCount"))
            for d in brutos if d.get("webVideoUrl")], custo


# ---------- Recomendações ----------
def github():
    desde = (AGORA - timedelta(days=30)).date().isoformat()
    tok = os.environ.get("GITHUB_TOKEN")
    achados = []
    for termo in REC["github"]:
        try:
            q = urllib.parse.urlencode({"q": f"{termo} created:>{desde}", "sort": "stars", "per_page": 6})
            for r in pedir("https://api.github.com/search/repositories?" + q, None,
                           {"Authorization": "Bearer " + tok} if tok else {})["items"]:
                # Nomes típicos de programa pirata: estrelas falsas e risco de vírus.
                if re.search(REC["repositorio_excluido"], r["full_name"], re.I):
                    continue
                achados.append({"fonte": "GitHub", "titulo": r["full_name"], "descricao": (r["description"] or "")[:300],
                                "estrelas": r["stargazers_count"], "criado": r["created_at"][:10],
                                "licenca": (r["license"] or {}).get("spdx_id"), "busca": termo, "link": r["html_url"]})
        except Exception as e:
            falhou(f"GitHub '{termo}'", e)
        time.sleep(1 if tok else 7)
    return sorted(unicos(achados), key=lambda r: -r["estrelas"])


def hackernews():
    desde, achados = int(time.time()) - 14 * 86400, []
    for termo in REC["hackernews"]:
        try:
            q = urllib.parse.urlencode({"query": termo, "tags": "story", "hitsPerPage": 5,
                                        "numericFilters": f"created_at_i>{desde},points>4"})
            for h in pedir("https://hn.algolia.com/api/v1/search?" + q)["hits"]:
                conversa = "https://news.ycombinator.com/item?id=" + h["objectID"]
                achados.append({"fonte": "Hacker News", "titulo": h["title"], "pontos": h["points"],
                                "comentarios": h["num_comments"], "data": h["created_at"][:10],
                                "busca": termo, "link": h.get("url") or conversa, "conversa": conversa})
        except Exception as e:
            falhou(f"Hacker News '{termo}'", e)
    return sorted(unicos(achados), key=lambda h: -h["pontos"])


# ---------- Montagem ----------
def unicos(itens):
    vistos = {}
    for i in itens:
        vistos.setdefault(i["link"], i)
    return list(vistos.values())


def do_assunto(i):
    # A legenda inteira conta: no Instagram o assunto costuma vir depois do gancho.
    return (re.search(NICHO["assunto_obrigatorio"], i["_texto"], re.I)
            and not re.search(NICHO["assunto_excluido"], i["titulo"], re.I))


def marcar_novos(*listas):
    antigos = set()
    for arq in sorted(DADOS.glob("20*.json"))[-8:]:
        if arq.stem != HOJE:
            d = json.loads(arq.read_text(encoding="utf-8"))
            for lista in (d["nicho_mecanica"], *d["recomendacoes"].values()):
                antigos |= {i["link"] for i in lista}
    for lista in listas:
        for i in lista:
            i["novo"] = i["link"] not in antigos


def em_texto(r):
    def cel(v):
        return "?" if v is None else str(v).replace("|", "/")

    def tabela(itens):
        return ["| Novo | Rede | Título | Canal | Views | Coment. | Data | Link |", "|---|---|---|---|---|---|---|---|"] + [
            "| " + " | ".join(["sim" if i["novo"] else "", i["plataforma"], cel(i["titulo"][:110]), cel(i["canal"]),
                               cel(i["visualizacoes"]), cel(i["comentarios"]),
                               ("~" if i.get("data_aproximada") else "") + cel(i["data"]), i["link"]]) + " |" for i in itens]

    rec = r["recomendacoes"]
    s = [f"# Coleta de {r['data']}", "", f"Gerada em {r['gerado_em']}. Custo no Apify: US$ {r['custo_apify_usd']}.",
         "`?` = a fonte não informou. `~` = data aproximada.", ""]
    s += ["## Avisos", *[f"- {a}" for a in r["avisos"]], ""] if r["avisos"] else []
    s += ["## 1. Nicho de mecânica", "", *tabela(r["nicho_mecanica"]), "", "## 2. Recomendações", "", "### Repositórios e skills", "Estrelas não provam segurança: ler o código antes de instalar.", ""]
    s += [f"- {'(novo) ' if g['novo'] else ''}[{g['titulo']}]({g['link']}) · {g['estrelas']} estrelas · criado {g['criado']} · "
          f"licença {g['licenca'] or 'não informada'} · {g['descricao']}" for g in rec["repositorios"]]
    s += ["", "### Conversas e estudos"]
    s += [f"- {'(novo) ' if h['novo'] else ''}[{h['titulo']}]({h['link']}) · {h['pontos']} pontos · {h['data']}" for h in rec["conversas"]]
    s += ["", "### Vídeos de dicas", "", *tabela(rec["videos"]), ""]
    return "\n".join(s)


def principal():
    destino = DADOS / f"{HOJE}.json"
    if destino.exists() and "--forcar" not in sys.argv:
        print("A coleta de hoje já existe; nada a fazer.")
        return
    DADOS.mkdir(exist_ok=True)
    custo, nicho = 0, youtube(NICHO["youtube"])
    for nome, coletar in (("Instagram perfis", instagram), ("Instagram hashtags", instagram_hashtags), ("TikTok", tiktok)):
        if not APIFY:
            avisos.append(f"{nome} não coletado: falta o segredo APIFY_TOKEN")
            continue
        try:
            usado = gasto_do_mes()
            if usado >= CFG["parar_com_dolar_no_mes"]:
                avisos.append(f"{nome} não coletado: crédito do mês quase no fim (US$ {usado:.2f})")
                continue
            achados, gasto = coletar()
            nicho += achados
            uteis = [i for i in achados if do_assunto(i) and i["data"] and i["data"] >= LIMITE]
            print(f"{nome}: {len(achados)} recebidos, {len(uteis)} no assunto e no prazo, US$ {gasto:.4f}")
            print("  datas:", sorted(i["data"] or "?" for i in achados))
            custo += gasto
            if not achados:
                avisos.append(f"{nome}: nenhum resultado hoje")
        except Exception as e:
            falhou(nome, e)
    nicho = [i for i in unicos(nicho) if do_assunto(i)]
    videos = youtube(REC["youtube"])
    completar_youtube(nicho + videos)

    def recentes(lista, n):
        lista = [i for i in lista if not i["data"] or i["data"] >= LIMITE]
        return sorted(lista, key=lambda i: -(i["visualizacoes"] or 0))[:n]

    # Cota por rede, para o YouTube não esconder Instagram e TikTok.
    nicho = [i for rede, n in (("YouTube", 60), ("Instagram", 30), ("TikTok", 20))
             for i in recentes([x for x in nicho if x["plataforma"] == rede], n)]
    videos, repos, conversas = recentes(videos, 25), github()[:35], hackernews()[:15]
    if not nicho and not repos:
        sys.exit("Nenhuma fonte respondeu: " + "; ".join(avisos))
    marcar_novos(nicho, videos, repos, conversas)
    for i in nicho + videos:
        i.pop("_texto", None)
    r = {"data": HOJE, "gerado_em": AGORA.isoformat(timespec="minutes"), "custo_apify_usd": round(custo, 4),
         "avisos": avisos, "nicho_mecanica": nicho,
         "recomendacoes": {"repositorios": repos, "conversas": conversas, "videos": videos}}
    js, md = json.dumps(r, ensure_ascii=False, indent=1), em_texto(r)
    for nome in (HOJE, "ultimo"):
        (DADOS / f"{nome}.json").write_text(js, encoding="utf-8")
        (DADOS / f"{nome}.md").write_text(md, encoding="utf-8")
    print(f"nicho={len(nicho)} videos={len(videos)} repos={len(repos)} conversas={len(conversas)} custo={custo}")
    print("\n".join(avisos))


if __name__ == "__main__":
    principal()
