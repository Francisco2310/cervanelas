# Só Kanelas: Cervanelas

Site de venda e validação de ingressos (Pix via Mercado Pago, QR code ao portador com brasão, portaria pelo celular e painel administrativo).

> **Stack:** FastAPI • Jinja2 • SQLAlchemy 2.0 / Alembic • PostgreSQL & SQLite • Tailwind CSS compilado • Pix via Mercado Pago Orders API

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

Rotas disponíveis:

- `http://localhost:8000/` — Home pública (hero, seletor de quantidade, seção de line-up e estado "Vendas encerradas").
- `http://localhost:8000/lineup` — Programação do evento (lida de `content["lineup"]`).
- `http://localhost:8000/comprar?quantidade=N` — Confirmação do pedido (preserva `quantidade` ao passar por Entrar/Criar conta).
- `http://localhost:8000/pagamento/{order_id}` — Pagamento Pix (QR code, Copia e Cola, contador regressivo, polling e simulador dev).
- `http://localhost:8000/pagamento/{order_id}/status` — Endpoint JSON de polling/reconciliação do pedido.
- `http://localhost:8000/pagamento/{order_id}/confirmado` — Confirmação de pagamento (redireciona se ainda `pending`/`expired`).
- `http://localhost:8000/pagamento/{order_id}/expirado` — Estado de Pix expirado com opção de gerar novo Pix para a mesma quantidade.
- `http://localhost:8000/meus-ingressos` — Lista unificada (carrossel de QR codes ativos, pedidos pendentes, histórico de utilizados/reembolsados/expirados e estado sem ingresso).
- `http://localhost:8000/t/{token}` — Status público somente leitura do ingresso (`Válido` com QR + download, `Utilizado` com data/hora em UTC-3, `Inválido/Cancelado`, ou `404` amigável).
- `http://localhost:8000/t/{token}/qr.png` — QR code PNG com brasão centralizado (correção H, cacheado com `ETag`/`304`, `?download=1`, apenas para ingressos `paid`).
- `http://localhost:8000/equipe` — Portaria: login único por PIN (cookie assinado com `pin_version`, sem expiração por tempo, rate limit de 5 erros / 5 min).
- `http://localhost:8000/equipe/leitor` — Portaria: leitor de QR pela câmera traseira (`html5-qrcode` local) + busca manual por código curto (`SK-XXXX-XXXX`).
- `http://localhost:8000/webhooks/pagamentos` — Webhook assinado (HMAC-SHA256 no simulador) e idempotente.
- `http://localhost:8000/health` — Status da aplicação em JSON.
- `http://localhost:8000/criar-conta` — Cadastro de cliente (CPF, nascimento 18+, senha e aceite dos termos).
- `http://localhost:8000/entrar` — Login com e-mail e senha (rate limit 5 falhas / 5 min).
- `http://localhost:8000/sair` — Encerramento de sessão (`POST` com CSRF).
- `http://localhost:8000/conta` — Dados do usuário (CPF mascarado) e contagem de ingressos ativos.
- `http://localhost:8000/recuperar-senha` — Solicitação de link de redefinição (rate limit 3 / 10 min).
- `http://localhost:8000/verifique-email` — Confirmação neutra pós-solicitação.
- `http://localhost:8000/redefinir-senha/{token}` — Definição de nova senha (token de uso único, expira em 1 h).
- `http://localhost:8000/senha-alterada` — Confirmação de senha redefinida.
- `http://localhost:8000/termos` — Termos de Uso (Markdown com placeholders dinâmicos).
- `http://localhost:8000/privacidade` — Política de Privacidade / LGPD (Markdown com placeholders dinâmicos).
- `http://localhost:8000/reembolso` — Política de Cancelamento e Reembolso (Markdown com placeholders dinâmicos).
- `http://localhost:8000/_estilo` — Guia visual completo (somente com `APP_ENV=dev`; retorna `404` fora de `dev`).
- `http://localhost:8000/_estilo/qr-preview.png` — Prévia do QR code com o brasão no centro (`?color=burgundy` ou `?color=charcoal`, somente em `dev`).

### Variáveis de ambiente

| Variável | Padrão | Descrição |
|---|---|---|
| `SESSION_COOKIE_NAME` | `sk_session` | Nome do cookie assinado de sessão (`HttpOnly`, `SameSite=Lax`) |
| `SESSION_MAX_AGE_SECONDS` | `1209600` | Validade da sessão (14 dias) |
| `CSRF_COOKIE_NAME` | `sk_csrf` | Nome do cookie de proteção CSRF |
| `TERMS_VERSION` | `1.0` | Versão dos termos gravada no usuário no cadastro |
| `PASSWORD_RESET_TTL_MINUTES` | `60` | Expiração do link de recuperação de senha (1 h) |
| `EMAIL_PROVIDER` | `console` | `console` (somente `dev`/`test`), `smtp` (Gmail) ou `resend` |
| `EMAIL_FROM` | `República Só Kanelas <nao-responda@localhost>` | Remetente dos e-mails transacionais |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_USE_TLS` | `smtp.gmail.com` / `587` / vazio / vazio / `true` | Configuração SMTP real |
| `RESEND_API_KEY` | vazio | Chave da API Resend quando `EMAIL_PROVIDER=resend` |
| `PAYMENT_PROVIDER` | `fake` | `fake` (somente `dev`/`test`) ou `mercadopago` |
| `WEBHOOK_SECRET` | `dev-webhook-secret-troque` | Segredo HMAC-SHA256 para validar webhooks simulados |
| `MP_API_MODE` | `orders` | `orders` (Orders API `/v1/orders`, padrão D14) ou `payments` (legada `/v1/payments`) |
| `MP_ACCESS_TOKEN` | vazio | Credencial de teste ou produção do Mercado Pago |
| `MP_WEBHOOK_SECRET` | vazio | Assinatura secreta do painel Webhooks do Mercado Pago (`x-signature`) |
| `MP_API_BASE_URL` | `https://api.mercadopago.com` | URL base da API do Mercado Pago |
| `MP_TIMEOUT_SECONDS` | `15.0` | Timeout das requisições HTTP para o Mercado Pago |
| `STAFF_COOKIE_NAME` | `sk_staff` | Nome do cookie assinado da sessão de portaria (`pin_version`, sem expiração por tempo) |
| `STAFF_INITIAL_PIN` | `123456` | PIN inicial gravado em `event_config.pin_hash` apenas se estiver vazio (em `prod`, valor padrão `"123456"` é recusado) |
| `ADMIN_COOKIE_NAME` | `sk_admin` | Nome do cookie assinado da sessão administrativa |
| `ADMIN_SESSION_MAX_AGE_SECONDS` | `86400` | Validade da sessão do admin (24 h) |
| `ADMIN_INITIAL_USER` | `admin` | Usuário inicial do admin (populado se `event_config.admin_user` estiver vazio) |
| `ADMIN_INITIAL_PASSWORD` | `admin123456` | Senha inicial em dev/test (em `prod`, o valor padrão `"admin123456"` é recusado) |
| `ADMIN_PASSWORD_HASH` | vazio | Hash Argon2 opcional via `.env` (tem prioridade sobre `ADMIN_INITIAL_PASSWORD`) |
| `UPLOADS_DIR` | `data/uploads` | Diretório local onde as fotos enviadas pelo admin são armazenadas |

### Simulação de Pix em desenvolvimento (`APP_ENV=dev`)

Com `APP_ENV=dev` e `PAYMENT_PROVIDER=fake`:

1. Na Home (`/`), escolha a quantidade de ingressos e clique em **Comprar ingresso**.
2. Se não estiver logado, faça login ou cadastre-se — a quantidade será preservada no retorno para `/comprar?quantidade=N`.
3. Clique em **Gerar código Pix** para abrir `/pagamento/{order_id}`.
4. No card **Simulador Pix (somente APP_ENV=dev)**, use **Simular pagamento aprovado** ou **Simular Pix expirado**. Ambos assinam o payload com `WEBHOOK_SECRET` e passam pelo mesmo fluxo de verificação e idempotência do webhook.
5. Fora de `APP_ENV=dev`, o `FakePixProvider` é bloqueado com `RuntimeError` e a rota `/_dev/pagamentos/{id}/simular` retorna `404`.

## Testar QR code no celular pela rede Wi-Fi local

Para abrir os ingressos e testar a leitura do QR code em 2 celulares diferentes na mesma rede Wi-Fi:

1. Inicie o servidor acessível na rede local:

```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000
```

2. Descubra o IP da sua máquina (`ipconfig`) e abra no celular `http://<SEU_IP>:8000`.
3. Em modo `APP_ENV=dev`, quando `BASE_URL` aponta para `localhost`/`127.0.0.1`, os QR codes e links de compartilhamento gerados pela requisição via IP local usam automaticamente o mesmo IP da rede.
4. **Testar portaria no celular:** abra `http://<SEU_IP>:8000/equipe`, informe o PIN inicial (`123456` em dev). Como o navegador bloqueia a câmera embutida em `http://` (não-HTTPS), você pode usar a **câmera nativa do celular** apontando para o QR (ela abre `/t/{token}` direto na tela de confirmação porque o cookie da equipe está ativo) ou digitar o código curto `SK-XXXX-XXXX` em `/equipe/leitor`. Em produção com HTTPS, o leitor embutido funciona diretamente no navegador.

## Cancelamento e reembolso

- `GET /cancelar` — seleção individual de ingressos elegíveis (aceita `?codigo=SK-XXXX-XXXX`). Se não houver ingressos elegíveis, exibe a tela de cancelamento indisponível.
- `POST /cancelar` — processa o reembolso via `PaymentProvider.refund_payment`, invalida o ingresso imediatamente (`status='refunded'`, `refunded_at` gravado) e redireciona para a confirmação (PRG).
- `GET /cancelar/solicitado?r=<ids>` — confirmação do reembolso solicitado com o prazo dinâmico `event_config.refund_eta` ("pode levar até ...").
- `GET /cancelar/indisponivel` — regras e prazos configurados (`event_config.refund_days` e `event_config.cancellation_deadline`).
- Em `APP_ENV=dev`, a tela `/cancelar` exibe um checkbox discreto **MODO DEV** (`simular_erro=1`) para testar o estado **Erro no reembolso** (`502`) mantendo os ingressos ativos.

## Painel administrativo

Credenciais iniciais em desenvolvimento (`APP_ENV=dev`): usuário **`admin`**, senha **`admin123456`**. Em produção (`APP_ENV=prod`), defina `ADMIN_PASSWORD_HASH` ou uma senha forte em `ADMIN_INITIAL_PASSWORD` e troque pela página `/admin/senha`.

- `GET/POST /admin/entrar` — login do admin (rate limit de 5 erros / 5 min por IP, CSRF e aviso de senha padrão em dev).
- `POST /admin/sair` — encerra a sessão administrativa (`POST` com CSRF).
- `GET /admin` — dashboard com 5 cards de métricas, polling automático a cada 8 s, atalhos rápidos, últimos pedidos e últimas validações.
- `GET /admin/metricas` — endpoint JSON de métricas ao vivo (`401` JSON sem sessão).
- `GET /admin/ingressos` — busca por nome, e-mail, CPF (com ou sem pontuação), código curto ou `#pedido`, e filtro por status.
- `GET /admin/pedidos/{order_id}` — detalhe do pedido, comprador, pagamento Pix, histórico de reembolsos e reembolso manual excepcional (`POST /admin/ingressos/{ticket_id}/reembolsar` com confirmação obrigatória).
- `GET /admin/exportar` — página de exportação de contingência com links para CSV (`/admin/exportar/validos.csv`, UTF-8 BOM) e PDF imprimível (`/admin/exportar/validos.pdf`, A4 com brasão e faixa dupla vinho).
- `GET/POST /admin/configuracoes` — edição ao vivo de todos os parâmetros do evento (`event_date`, `venue`, `price_amount`, `sales_end`, `cancellation_deadline`, etc.).
- `POST /admin/configuracoes/pin` — troca de PIN da portaria (incrementa `pin_version` e desconecta imediatamente todas as sessões da equipe).
- `GET /admin/conteudo` — edição de textos da Home, contatos, gestão de line-up (adicionar/remover) e upload seguro de fotos (`hero`, `stage`, `bar`; JPG/PNG/WEBP até 5 MB; entrega via `GET /uploads/{filename}`).
- `GET /admin/entradas` — log cronológico de validações da portaria com contadores e filtros (`ok`, `used`, `invalid`, código curto).
- `GET/POST /admin/senha` — troca de senha do admin (invalida imediatamente sessões antigas).

## Integração com Mercado Pago (Orders API)

Por padrão, o projeto roda com `PAYMENT_PROVIDER=fake` (sem exigir credenciais). Para ativar a integração real/sandbox com o Mercado Pago sobre a **Orders API (`/v1/orders`)**:

1. No painel de desenvolvedores do Mercado Pago, copie o **Access Token** (sandbox ou produção) e a **Assinatura secreta** do webhook.
2. Configure o `.env`:

```env
PAYMENT_PROVIDER=mercadopago
MP_API_MODE=orders
MP_ACCESS_TOKEN=<SEU_ACCESS_TOKEN>
MP_WEBHOOK_SECRET=<SUA_ASSINATURA_SECRETA>
```

3. No painel **Webhooks** do Mercado Pago, aponte a URL para `https://<SEU_DOMINIO>/webhooks/pagamentos` e habilite o evento **Order** (ou **Payments**, se usar `MP_API_MODE=payments`).
4. Valide a configuração localmente sem expor segredos:

```powershell
.\.venv\Scripts\python.exe scripts\verify_mp_sandbox.py
```

Para criar e consultar uma ordem Pix de teste de **R$ 1,00** no sandbox:

```powershell
.\.venv\Scripts\python.exe scripts\verify_mp_sandbox.py --criar-pix-teste
```

> Os valores de `MP_ACCESS_TOKEN` e `MP_WEBHOOK_SECRET` nunca são exibidos nem gravados em log. Fora de `APP_ENV=dev`, o `FakePixProvider`, `/_estilo`, `/_dev/pagamentos/{id}/simular` e `simular_erro=1` permanecem bloqueados.

## Deploy e preparação do evento

- **Guia completo (3 partes):** [docs/deploy-e-evento.md](docs/deploy-e-evento.md) — staging grátis (Render + Neon), virada para produção oficial e checklist do dia do evento.
- **Painel de prontidão ao vivo:** `/admin/checklist` — verifica ambiente, HTTPS, `SECRET_KEY`, Mercado Pago/webhook, e-mail, admin/PIN, placeholders `{{...}}` e exibe a URL do webhook pronta para copiar.
- **Sincronização manual RF12:** botão **"Sincronizar pendentes"** em `/admin` e `/admin/checklist` (`POST /admin/pedidos/reconciliar`).
- **Verificador CLI (sem expor segredos):**

```powershell
.\.venv\Scripts\python.exe scripts\preflight_check.py --mode staging
.\.venv\Scripts\python.exe scripts\preflight_check.py --mode prod
```

- **Migração e seed idempotentes:**

```powershell
.\.venv\Scripts\python.exe scripts\migrate_and_seed.py
```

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
