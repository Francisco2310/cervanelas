# Só Kanelas: Cervanelas

Site de venda e validação de ingressos (Pix via Mercado Pago, QR code ao portador com brasão, portaria pelo celular e painel administrativo).

> **Status atual:** Fase 1 — Fundação e sistema visual (aprovada).

## Requisitos

- Windows + PowerShell 5.1 (comandos abaixo não usam `&&`).
- Python 3.12+ (ambiente virtual em `.venv`).
- Node.js (para compilar Tailwind e copiar fontes/ícones locais).

## Configuração inicial (PowerShell)

1. Crie seu arquivo `.env` local a partir do exemplo:

```powershell
Copy-Item .env.example .env
```

2. Gere uma `SECRET_KEY` forte e coloque no `.env`:

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
```

3. Copie fontes/ícones locais e compile o Tailwind CSS:

```powershell
npm.cmd run build
```

4. Aplique as migrações do banco local (SQLite em `data/app.db`):

```powershell
.\.venv\Scripts\alembic.exe upgrade head
```

## Como rodar o servidor local

```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --reload
```

Rotas disponíveis na Fase 1:

- `http://localhost:8000/` — Página mínima de fundação (usa layout base, brasão e placeholders do banco).
- `http://localhost:8000/health` — Status da aplicação em JSON.
- `http://localhost:8000/_estilo` — Guia visual completo (somente com `APP_ENV=dev`; retorna `404` fora de `dev`).
- `http://localhost:8000/_estilo/qr-preview.png` — Prévia do QR code com o brasão no centro (`?color=burgundy` ou `?color=charcoal`, somente em `dev`).

## Como rodar os testes

```powershell
.\.venv\Scripts\pytest.exe
```

## Regenerar o brasão vetorial (opcional)

Os arquivos finais já estão versionados em `app/static/brand/`. Caso precise regerar a partir de `referencias/brasao-base.jpg`:

```powershell
.\.venv\Scripts\python.exe scripts\brand\generate_brand.py
node scripts\brand\render_png.mjs
```
