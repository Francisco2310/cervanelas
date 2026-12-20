# Só Kanelas: Cervanelas

Plataforma web completa para venda de ingressos universitários via **Pix (Mercado Pago Orders API)**, carteira digital com **QR Code personalizado**, **portaria mobile** com validação atômica contra duplicidade e **painel administrativo** com controle em tempo real e exportação offline.

> **Stack:** FastAPI · Jinja2 · SQLAlchemy 2.0 / Alembic · PostgreSQL & SQLite · Tailwind CSS compilado · Pix (Orders API)

---

## Funcionalidades principais

- **Checkout Pix Transparente:** criação de pedidos com tempo de expiração configurável, exibição de QR Code e Copia e Cola sem sair do site, confirmação exclusiva via **webhook assinado (`x-signature` HMAC-SHA256) e idempotente**, além de rotina periódica de reconciliação em background para pagamentos pendentes.
- **Carteira Digital e QR Code:** geração no servidor de QR Codes em nível de correção H com o brasão vetorial centralizado, cache HTTP (`ETag`/`304`), carrossel de ingressos ativos e compartilhamento rápido via Web Share API.
- **Portaria Mobile (`/equipe`):** acesso por PIN único invalidável instantaneamente (`pin_version`), leitor de câmera embutido (`html5-qrcode` local, sem CDN), busca manual por código curto (`SK-XXXX-XXXX`), baixa atômica (`UPDATE ... WHERE status = 'paid'`) contra entradas simultâneas e log completo de auditoria.
- **Cancelamento e Painel Administrativo (`/admin`):** estorno Pix automático parcial por ingresso dentro do prazo, reembolso manual excepcional, dashboard com métricas ao vivo, edição dinâmica de dados/line-up/fotos, checklist de prontidão para o evento e exportação de contingência em **CSV** e **PDF imprimível A4**.

---

## Stack e segurança

| Camada | Tecnologias / Práticas |
| --- | --- |
| **Backend** | Python 3.12+, FastAPI, Jinja2, SQLAlchemy 2.0, Alembic, `httpx` |
| **Banco de dados** | PostgreSQL (`psycopg` v3) em produção; SQLite em desenvolvimento e testes |
| **Frontend** | Tailwind CSS compilado, fontes e ícones SVG locais, JS mínimo, temas claro e escuro |
| **Mídia & Export** | `qrcode` + Pillow (QR com brasão), `html5-qrcode` (câmera local), `fpdf2` (PDF A4) |
| **Segurança** | Senhas/PIN em Argon2id, cookies assinados, CSRF, rate limit, validação 18+/CPF, headers HTTP de segurança (HSTS em produção) e travas anti-configuração insegura em `APP_ENV=prod` |
| **Deploy** | Container Docker multi-stage (não-root), compatível com qualquer ambiente ASGI/Linux, script idempotente de migração/seed e verificador de pré-voo |

---

## Estrutura do projeto

```text
app/
  content/legal/       # Termos, Privacidade (LGPD) e Política de Reembolso em Markdown
  routers/             # Rotas (público, auth, checkout, ingressos, portaria, reembolso, admin)
  services/            # Regras de negócio, MercadoPagoProvider, QR, exportações e segurança
  static/              # Marca vetorial, fontes, ícones, JS local e CSS compilado
  templates/           # Templates Jinja2 baseados em macros compartilhadas
alembic/               # Migrações de banco de dados
scripts/               # Migração/seed, diagnóstico Mercado Pago, preflight e build de assets
tests/                 # Suíte pytest (regras de negócio, concorrência, mocks HTTP e segurança)
Dockerfile
.env.production.example
```

---

## Como executar localmente

O projeto roda sem exigir credenciais externas usando o provedor Pix simulado (`PAYMENT_PROVIDER=fake`) e e-mail em console (`EMAIL_PROVIDER=console`).

```powershell
# 1. Crie o .env local (e gere uma SECRET_KEY forte se desejar)
Copy-Item .env.example .env

# 2. Instale dependências e compile os assets/CSS (opcional se já compilado)
npm.cmd run build

# 3. Aplique as migrações (SQLite em data/app.db)
.\.venv\Scripts\alembic.exe upgrade head

# 4. Inicie o servidor
.\.venv\Scripts\uvicorn.exe app.main:app --reload
```

> **Credenciais iniciais em desenvolvimento (`APP_ENV=dev`):**
> - Admin (`/admin`): usuário `admin` · senha `admin123456`
> - Portaria (`/equipe`): PIN `123456`
>
> *(Em produção, os valores padrão são recusados automaticamente.)*

---

## Principais rotas

| Rota | Descrição |
| --- | --- |
| `/` | Página inicial do evento, seleção de quantidade e compra |
| `/lineup` | Programação oficial e atrações |
| `/meus-ingressos` | Carteira do comprador, QR Codes, histórico e cancelamento |
| `/equipe` | Acesso da portaria e leitor de QR Code |
| `/admin` | Painel administrativo, configurações, exportações e checklist |

---

## Mercado Pago, produção e deploy

1. Para ativar o pagamento real ou sandbox via **Orders API (`/v1/orders`)**, preencha no `.env`:
   ```env
   PAYMENT_PROVIDER=mercadopago
   MP_API_MODE=orders
   MP_ACCESS_TOKEN=<seu_access_token>
   MP_WEBHOOK_SECRET=<sua_assinatura_secreta>
   ```
2. Valide a integração sem expor segredos:
   ```powershell
   .\.venv\Scripts\python.exe scripts\verify_mp_sandbox.py --criar-pix-teste
   ```
3. Verifique a prontidão para staging ou produção:
   ```powershell
   .\.venv\Scripts\python.exe scripts\preflight_check.py --mode staging
   .\.venv\Scripts\python.exe scripts\preflight_check.py --mode prod
   ```

A aplicação segue o padrão *12-Factor App* e pode ser executada em qualquer servidor Linux, VPS ou plataforma de containers (veja [.env.production.example](.env.production.example)):

```powershell
# Via Docker (multi-stage, usuário não-root)
docker build -t cervanelas .
docker run --env-file .env -p 8000:8000 cervanelas

# Ou diretamente via ASGI com PostgreSQL configurado em DATABASE_URL
python scripts/migrate_and_seed.py
uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
```

---

## Testes

```powershell
.\.venv\Scripts\pytest.exe
```

A suíte cobre validação de CPF/maioridade (18+), idempotência e assinatura `x-signature` do webhook, expiração e reconciliação de Pix, reembolso parcial individual, concorrência real com múltiplas threads na portaria, exportação CSV/PDF, migrações Alembic e travas de segurança em produção.
