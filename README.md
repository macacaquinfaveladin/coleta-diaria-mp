# Coleta diária MP Group

Todo dia, por volta das 5h30 de Brasília, o GitHub Actions coleta vídeos públicos de mecânica e novidades de animação e Claude.

- Mais recente: [`dados/ultimo.md`](dados/ultimo.md) (leitura) e [`dados/ultimo.json`](dados/ultimo.json) (dados)
- Por dia: `dados/AAAA-MM-DD.json` e `.md`
- Buscas, perfis, hashtags e teto de gasto: `config.json`
- Rodar na hora: aba **Actions** → **Coleta diária** → **Run workflow**

Segredos (Settings → Secrets and variables → Actions): `APIFY_TOKEN` (Instagram e TikTok) e `YOUTUBE_API_KEY` (comentários e data exata do YouTube).
