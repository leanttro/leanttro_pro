# Prospector IA — Leanttro

Projeto reorganizado em backend Python/FastAPI concentrado, frontend HTML/CSS/JavaScript e serviço Baileys para WhatsApp. O banco principal é SQLite persistido em `/data/db.sqlite`.

## Estrutura

```text
.
├── api/
│   ├── app.py                 # API, autenticação, SQLite, diagnóstico, IA e regras
│   └── requirements.txt
├── frontend/
│   ├── index.html
│   ├── login.html
│   ├── dashboard.html         # SPA em HTML/CSS/JS sem React/Vite
│   ├── admin.html
│   └── nginx.conf             # proxy /api para o serviço api
├── baileys/
│   ├── index.js
│   └── package.json
├── Dockerfile.api
├── Dockerfile.frontend
├── Dockerfile.baileys
├── docker-compose.yml
└── .env.example
```

## O que foi preservado / reorganizado

- Rotas originais de autenticação, contatos, campanhas, conversas, WhatsApp, leads, enriquecimento, oportunidades, catálogo de serviços, diagnóstico digital, configurações de IA, descoberta programada, analytics e chatbot.
- Integrações já presentes no código-fonte: Serper/Google Maps, ReceitaWS, LinkedIn via Serper, Groq e Baileys.
- Lógica de diagnóstico técnico e pontuação heurística foi incorporada ao `api/app.py`; não depende mais de módulos Python separados.
- O frontend React/Vite foi removido. A nova interface usa HTML, CSS e JavaScript e inclui navegação para Dashboard, Busca de leads, Leads, Enriquecimento, Oportunidades, Campanhas, WhatsApp, Conversas, Assistente IA, Analytics, Configurações e Administração.
- Redis permanece como serviço auxiliar para filas e comunicação do Baileys. Não substitui o SQLite.

## SQLite e persistência

- Caminho: `/data/db.sqlite`.
- O schema e migrações são executados automaticamente na inicialização.
- Conexões habilitam WAL, `busy_timeout=30000` e `foreign_keys=ON`.
- O volume `prospector_data` persiste o banco durante recriações e atualizações dos containers.
- Sessão WhatsApp persiste no volume `baileys_session`; Redis usa `redis_data`.

Faça backup antes de atualizar a aplicação. Exemplo no host:

```bash
docker compose exec api python -c "import shutil; shutil.copy2('/data/db.sqlite','/data/db-backup.sqlite')"
```

## Deploy no Dokploy (3 serviços)

| # | Tipo | Nome | O que é | Domínio |
|---|------|------|---------|---------|
| 1 | **Database → Redis** | `prospector-redis` | fila | não |
| 2 | **Application** (Dockerfile `Dockerfile.app`) | `prospector` | Nginx + `app.py` | `prospector.leanttro.com` |
| 3 | **Compose** (`docker-compose.yml`) | `prospector-baileys` | WhatsApp (QR Code nos Logs) | não |

### 1. Redis (Database)
Create Service → Database → Redis. Deploy e copie a **Internal Connection URL** (`redis://default:SENHA@HOST:6379`).

### 2. Application (frontend + API)
1. Create Service → Application, mesmo repositório, branch `main`.
2. Build Type **Dockerfile**, Docker File `Dockerfile.app`, Context `.`
3. **Environment**:
```
SECRET_KEY=<openssl rand -hex 32>
REDIS_URL=<Internal Connection URL do Redis>
BAILEYS_URL=http://prospector-baileys:3000
GROQ_API_KEY=
SERPER_API_KEY=
ADMIN_TOKEN=
DB_PATH=/data/db.sqlite
```
4. **Advanced → Volumes → Add Volume Mount**: tipo Volume, nome `prospector_data`, Mount Path `/data` (guarda o SQLite).
5. **Domains → Add**: Host `prospector.leanttro.com`, Path `/`, Container Port `80`, HTTPS + Let's Encrypt.
6. Deploy. Anote o **App Name** (aba General, ex.: `prospector-abc123`): é o hostname interno da API.

### 3. Compose (Baileys)
1. Create Service → Compose, tipo Docker Compose, mesmo repositório, Compose Path `./docker-compose.yml`.
2. **Environment**:
```
REDIS_URL=<mesma Internal Connection URL>
API_WEBHOOK_URL=http://<APP_NAME_DA_APPLICATION>:8000/webhook/mensagem
USUARIO_ID=1
```
3. Sem domínio. Deploy e abra **Logs** para escanear o QR Code.

### Verificação
- `https://prospector.leanttro.com/health` → `ok`
- `https://prospector.leanttro.com/api/` → JSON da API

## Primeiro usuário

A API possui `POST /auth/register` para registrar usuário. Faça o primeiro cadastro pela chamada abaixo, ajustando os dados:

```bash
curl -X POST https://prospector.leanttro.com/api/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"nome":"Administrador","email":"admin@seudominio.com","senha":"troque-esta-senha"}'
```

Depois, entre pela tela de login. O endpoint `/auth/register` está aberto no código original; restrinja-o após criar o administrador caso o ambiente seja exposto publicamente.

## Variáveis e integrações

| Variável | Obrigatória | Uso |
|---|---:|---|
| `SECRET_KEY` | Sim | Assinatura dos tokens JWT |
| `GROQ_API_KEY` | Não | Interpretação, recomendações, personalização e chatbot |
| `SERPER_API_KEY` | Para busca | Google Maps/Serper e pesquisa pública de perfis |
| `ADMIN_TOKEN` | Conforme rotas admin | Token administrativo legado |
| `USUARIO_ID` | Não | Identificador usado pelo serviço Baileys |
| `DOKPLOY_NETWORK` | Sim no Compose atual | Nome da rede externa Docker do Dokploy |

ReceitaWS e Nominatim são chamadas externas feitas pelo backend. Baileys precisa parear o WhatsApp escaneando o QR Code na tela WhatsApp.

## Observações importantes

- Chaves externas não estão incluídas. Sem `SERPER_API_KEY`, buscas e pesquisas Serper não funcionam; sem `GROQ_API_KEY` (ou chave própria configurada), recursos que dependem de IA não geram respostas; o WhatsApp exige pareamento ativo.
- O código legado mantém fluxos e contratos de API originais. A interface HTML cobre os principais fluxos, mas algumas operações avançadas continuam disponíveis diretamente pelas rotas documentadas na API e podem precisar de refinamento visual.
- A execução em um único processo da API mantém o worker de campanhas, follow-ups, enriquecimento e descoberta programada junto ao backend; Redis continua necessário.
- O serviço frontend faz proxy `/api/*` para a API removendo o prefixo `/api`.
- Configure política de privacidade, consentimento e opt-out antes de executar campanhas. A ferramenta não deve ser usada para mensagens não solicitadas; respeite bloqueios e solicitações de interrupção.

## Verificações realizadas nesta entrega

Os testes efetivamente executados e seus resultados devem ser conferidos na seção de validação informada junto ao arquivo ZIP. Integrações externas dependem das credenciais e serviços disponíveis no ambiente de implantação.


## Relatório de validação desta versão

**Executado neste ambiente:**
- Compilação sintática de `api/app.py` com `py_compile`: aprovada.
- Importação do aplicativo FastAPI com stubs apenas para os pacotes ausentes no ambiente de validação: aprovada; 62 rotas registradas e OpenAPI com 47 caminhos.
- Inicialização real do schema SQLite: aprovada; 19 tabelas criadas.
- Verificação de `journal_mode=WAL`, `foreign_keys=1` e `busy_timeout=30000`: aprovada.
- Operações de gravação/leitura de usuário, lead e contato no SQLite: aprovadas. CRUD de contato, criação de campanha e consultas das listas de leads/oportunidades foram exercitados diretamente. O hash de senha foi simulado nesse teste por ausência do pacote bcrypt no ambiente.
- Diagnóstico de empresa sem site e cálculo determinístico dos scores: aprovados.
- Verificação sintática dos scripts JavaScript do login e dashboard com Node.js: aprovada.
- Verificação sintática do `baileys/index.js` com Node.js: aprovada.
- Leitura/parse do `docker-compose.yml` como YAML: aprovada.

**Não executado / depende do ambiente:**
- `docker compose config`, build e inicialização dos containers: não executados porque o Docker CLI não está instalado no ambiente desta geração.
- Teste ponta a ponta real de login com bcrypt, Redis, Baileys, Groq, Serper, ReceitaWS e envio WhatsApp: não executado; exige dependências instaladas, credenciais e serviços ativos.
- Fluxos de follow-up de orçamento separados dos follow-ups de prospecção: o código de origem não possuía um fluxo de orçamento próprio nem um tipo de follow-up para orçamento; esse fluxo não foi inventado nesta reorganização.
- Importação CSV e telas avançadas de administração/gestão de planos continuam disponíveis pelas rotas preservadas da API; a interface desta versão cobre os fluxos principais, mas não recria cada formulário administrativo legado.
