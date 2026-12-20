"""
PROSPECTOR IA — Backend unificado (app.py + ia.py + fila.py)
"""
import os, json, csv, io, bcrypt, re, asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, date, time
from typing import Optional

import sqlite3
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException, Depends, UploadFile, File, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
import jwt
import httpx
import redis.asyncio as aioredis



# --- SQLITE EMBUTIDO: banco, schema e migrações ---
DB_PATH = os.getenv("DB_PATH", "/data/db.sqlite")

# Janela de horário (horario_inicio/fim): DESLIGADA por padrão. Ligue com RESPEITAR_HORARIO=1.
RESPEITAR_HORARIO = os.getenv("RESPEITAR_HORARIO", "0") == "1"

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS planos (
 id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS usuarios (
 id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
 senha_hash TEXT NOT NULL, plano_id INTEGER, ativo INTEGER NOT NULL DEFAULT 1,
 groq_key TEXT, usar_ia_propria INTEGER NOT NULL DEFAULT 0,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(plano_id) REFERENCES planos(id)
);
CREATE TABLE IF NOT EXISTS contacts (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL,
 nome TEXT NOT NULL, telefone TEXT NOT NULL, empresa TEXT, cargo TEXT, notas TEXT,
 status TEXT DEFAULT 'pendente', responsavel_telefone TEXT,
 criado_em TEXT DEFAULT CURRENT_TIMESTAMP, atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(usuario_id, telefone), FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS campaigns (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL, nome TEXT NOT NULL,
 velocidade INTEGER DEFAULT 60, total_contatos INTEGER DEFAULT 0, enviados INTEGER DEFAULT 0,
 status TEXT DEFAULT 'rascunho', criado_em TEXT DEFAULT CURRENT_TIMESTAMP,
 atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS campaign_contacts (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL, contact_id INTEGER NOT NULL,
 status TEXT DEFAULT 'pendente', enviado_em TEXT,
 UNIQUE(campaign_id, contact_id),
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE,
 FOREIGN KEY(contact_id) REFERENCES contacts(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS conversations (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL, contact_id INTEGER,
 campaign_id INTEGER, jid TEXT, status TEXT DEFAULT 'ativa', modo TEXT DEFAULT 'ia',
 criado_em TEXT DEFAULT CURRENT_TIMESTAMP, atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE,
 FOREIGN KEY(contact_id) REFERENCES contacts(id) ON DELETE SET NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS messages (
 id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL, role TEXT NOT NULL,
 content TEXT, midia_url TEXT, midia_tipo TEXT, timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS followups (
 id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL,
 agendado_para TEXT NOT NULL, enviado INTEGER DEFAULT 0, enviado_em TEXT,
 FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS analytics_daily (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL, data TEXT NOT NULL,
 abordados INTEGER DEFAULT 0, responderam INTEGER DEFAULT 0, qualificados INTEGER DEFAULT 0,
 convertidos INTEGER DEFAULT 0, msgs_enviadas INTEGER DEFAULT 0, msgs_recebidas INTEGER DEFAULT 0,
 UNIQUE(usuario_id, data), FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS ai_config (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL UNIQUE,
 persona_nome TEXT, prompt_sistema TEXT, temperatura REAL DEFAULT 0.7, modelo TEXT,
 produto_nome TEXT, produto_descricao TEXT, produto_preco TEXT,
 midia_abertura_url TEXT, midia_abertura_tipo TEXT, midia_abertura_caption TEXT,
 midia_fechamento_url TEXT, midia_fechamento_tipo TEXT, midia_fechamento_caption TEXT,
 gatilhos_parada TEXT, horario_inicio TEXT DEFAULT '08:00', horario_fim TEXT DEFAULT '18:00',
 delay_mensagens INTEGER DEFAULT 3, max_followups INTEGER DEFAULT 2,
 intervalo_followup INTEGER DEFAULT 24, atualizado_em TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS leads (
 id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL, telefone TEXT, whatsapp TEXT,
 endereco TEXT, bairro TEXT, cidade TEXT, nicho TEXT, place_id TEXT UNIQUE, maps_url TEXT,
 website TEXT, rating TEXT, lat TEXT, lng TEXT, cnpj TEXT, porte TEXT, socios TEXT,
 situacao_cadastral TEXT, linkedin_url TEXT, score_ia INTEGER, score_justificativa TEXT,
 mensagem_wpp TEXT, status TEXT DEFAULT 'pendente', enriched_at TEXT,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_contacts_user ON contacts(usuario_id);
CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(usuario_id);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_followups_pending ON followups(enviado, agendado_para);
CREATE INDEX IF NOT EXISTS idx_leads_city_niche ON leads(cidade, nicho);
CREATE TABLE IF NOT EXISTS lid_map (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL, lid TEXT NOT NULL,
 telefone TEXT NOT NULL, criado_em TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(usuario_id, lid)
);
CREATE TABLE IF NOT EXISTS service_catalog (
 id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL UNIQUE, descricao TEXT NOT NULL,
 ativo INTEGER NOT NULL DEFAULT 1, palavras_chave TEXT DEFAULT '', prioridade INTEGER DEFAULT 0,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS prospector_settings (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL UNIQUE,
 limite_tokens_diario INTEGER NOT NULL DEFAULT 100000, modelo_economico TEXT DEFAULT 'openai/gpt-oss-20b',
 modelo_avancado TEXT DEFAULT 'openai/gpt-oss-120b', diagnostico_automatico INTEGER DEFAULT 0,
 exigir_aprovacao_envio INTEGER DEFAULT 1, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
INSERT OR IGNORE INTO service_catalog(nome, descricao, ativo, palavras_chave, prioridade) VALUES
 ('Criação de sites', 'Sites institucionais e landing pages para apresentar serviços e gerar contatos.', 1, 'sem site;site inexistente;landing page;presença digital', 100),
 ('Reformulação de sites', 'Modernização de sites antigos, pouco claros ou com problemas de navegação e conversão.', 1, 'site antigo;site lento;sem responsividade;problemas de navegação', 90),
 ('Postagem Otimizada', 'Adaptação de um conteúdo para blog, Instagram, YouTube, Google Meu Negócio e outros canais escolhidos.', 1, 'instagram;conteúdo;publicações;redes sociais;blog', 80),
 ('Automações e sistemas', 'Automação de tarefas e desenvolvimento de ferramentas e integrações personalizadas.', 1, 'processo manual;integração;automação;sistema', 70),
 ('Manutenção e melhorias', 'Correções técnicas, suporte e evolução de sites existentes.', 1, 'erro técnico;site fora do ar;links quebrados;manutenção', 60);

CREATE TABLE IF NOT EXISTS digital_diagnoses (
 id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER NOT NULL UNIQUE,
 site_json TEXT NOT NULL DEFAULT '{}', instagram_json TEXT NOT NULL DEFAULT '{}',
 google_json TEXT NOT NULL DEFAULT '{}', evidence_json TEXT NOT NULL DEFAULT '[]',
 score_digital INTEGER, score_comercial INTEGER, recommended_service TEXT,
 diagnosis_status TEXT NOT NULL DEFAULT 'pending', ai_summary TEXT, approach_json TEXT,
 analyzed_at TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(lead_id) REFERENCES leads(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_diagnoses_lead ON digital_diagnoses(lead_id);
CREATE TABLE IF NOT EXISTS ai_usage_daily (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL, data TEXT NOT NULL,
 chamadas INTEGER DEFAULT 0, tokens_estimados INTEGER DEFAULT 0,
 UNIQUE(usuario_id, data), FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS global_suppression (
 id INTEGER PRIMARY KEY AUTOINCREMENT, telefone TEXT NOT NULL UNIQUE,
 motivo TEXT DEFAULT 'opt_out', origem TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS whatsapp_suppression (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL,
 telefone TEXT NOT NULL, motivo TEXT DEFAULT 'opt_out', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(usuario_id, telefone), FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_suppression_user_phone ON whatsapp_suppression(usuario_id, telefone);
CREATE TABLE IF NOT EXISTS discovery_rules (
 id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL,
 nome TEXT NOT NULL, nicho TEXT NOT NULL, cidade TEXT NOT NULL, bairro TEXT,
 ativo INTEGER NOT NULL DEFAULT 1, intervalo_horas INTEGER DEFAULT 24,
 ultima_execucao TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_discovery_active ON discovery_rules(ativo, ultima_execucao);

INSERT OR IGNORE INTO planos(nome) VALUES ('Free'), ('Pro'), ('Enterprise');
INSERT OR IGNORE INTO service_catalog(nome, descricao, palavras_chave) VALUES
 ('Criação de sites', 'Sites institucionais, landing pages e presença digital profissional', 'site,sem site,landing page,institucional'),
 ('Reformulação de sites', 'Modernização, responsividade, conteúdo e conversão de sites existentes', 'site antigo,desatualizado,responsivo,conversão'),
 ('Automações e sistemas', 'Automação de processos, integrações e ferramentas personalizadas', 'processo manual,automação,sistema,integração'),
 ('Postagem Otimizada', 'Adaptação de um conteúdo para blog, Instagram, YouTube e outros canais', 'instagram,conteúdo,redes sociais,publicações'),
 ('Manutenção e melhorias', 'Suporte técnico, correções e evolução contínua de sites', 'erro,site fora do ar,manutenção,correção');
"""


# Migrações aditivas: preservam bancos SQLite já existentes.
def migrate_db(conn):
    columns = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    additions = {
        "instagram_url": "TEXT", "potential_score": "INTEGER", "digital_score": "INTEGER",
        "score_comercial": "INTEGER", "score_digital": "INTEGER", "recommended_service": "TEXT",
        "recommendation_reason": "TEXT", "diagnostic_status": "TEXT DEFAULT 'nao_analisado'",
        "diagnostic_at": "TEXT", "diagnosis_at": "TEXT", "opportunity_status": "TEXT",
        "evidence_json": "TEXT", "conversation_classification": "TEXT",
        "opt_out": "INTEGER NOT NULL DEFAULT 0"
    }
    for name, definition in additions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE leads ADD COLUMN {name} {definition}")
    conv_columns = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    if "classificacao" not in conv_columns:
        conn.execute("ALTER TABLE conversations ADD COLUMN classificacao TEXT DEFAULT 'frio'")
    conn.commit()

def _regexp_replace(value, pattern, replacement):
    if value is None:
        return None
    return re.sub(pattern, replacement, str(value))

def connect():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.create_function("regexp_replace", 3, _regexp_replace)
    return conn

def init_db():
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        migrate_db(conn)
        conn.commit()
    finally:
        conn.close()

def adapt_sql(sql):
    sql = re.sub(r"\bNOW\s*\(\s*\)", "CURRENT_TIMESTAMP", sql, flags=re.I)
    sql = re.sub(r"\bILIKE\b", "LIKE", sql, flags=re.I)
    sql = sql.replace("%s", "?")
    return sql

# --- DIAGNÓSTICO DIGITAL EMBUTIDO ---
class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(); self.title=False; self.title_text=[]; self.meta_desc=''; self.viewport=False
        self.whatsapp=False; self.form=False; self.links=[]; self.forms=0
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag=='title': self.title=True
        if tag=='meta' and a.get('name','').lower()=='description': self.meta_desc=a.get('content','').strip()
        if tag=='meta' and a.get('name','').lower()=='viewport': self.viewport=True
        if tag=='a':
            href=a.get('href',''); self.links.append(href)
            if re.search(r'wa\.me|api\.whatsapp\.com|whatsapp', href, re.I): self.whatsapp=True
        if tag=='form': self.forms += 1
    def handle_endtag(self, tag):
        if tag=='title': self.title=False
    def handle_data(self, data):
        if self.title: self.title_text.append(data)

def _normalizar_url(raw):
    raw=(raw or '').strip()
    if not raw: return None
    if not re.match(r'^https?://', raw, re.I): raw='https://'+raw
    u=urlparse(raw)
    if not u.hostname: return None
    return raw

async def diagnosticar_site(url):
    url=_normalizar_url(url)
    if not url:
        return {"site_verificado":False,"motivo":"Empresa sem endereço de site informado.","evidencias":[],"tecnico":{}}
    result={"site_verificado":True,"url":url,"evidencias":[],"tecnico":{}}
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True, headers={"User-Agent":"LeanttroProspector/1.0 (+diagnostico tecnico)"}) as client:
            r=await client.get(url)
        content=r.text[:1_000_000] if 'text/html' in r.headers.get('content-type','').lower() else ''
        parser=_PageParser(); parser.feed(content)
        https=urlparse(str(r.url)).scheme=='https'
        checks={"http_status":r.status_code,"site_abre":200<=r.status_code<400,"https":https,
                "titulo":bool(''.join(parser.title_text).strip()),"meta_description":bool(parser.meta_desc),
                "viewport_mobile":parser.viewport,"whatsapp":parser.whatsapp,"formulario":parser.forms>0,
                "url_final":str(r.url)}
        result['tecnico']=checks
        labels=[('site_abre','Página respondeu com status HTTP '+str(r.status_code)),('https','Conexão HTTPS identificada'),('titulo','Título da página encontrado'),('meta_description','Meta description encontrada'),('viewport_mobile','Meta viewport para dispositivos móveis encontrada'),('whatsapp','Link de WhatsApp encontrado no HTML'),('formulario','Formulário encontrado no HTML')]
        result['evidencias']=[{"item":k,"resultado":v,"descricao":d} for k,d in labels]
        result['titulo_texto']=''.join(parser.title_text).strip()[:250]
        result['meta_description_texto']=parser.meta_desc[:400]
    except Exception as e:
        result['site_verificado']=False
        result['motivo']=f"Não foi possível acessar o site: {type(e).__name__}"
        result['evidencias']=[{"item":"acesso_site","resultado":False,"descricao":"Falha de acesso; isso não prova que o site esteja fora do ar para todos."}]
    return result

def calcular_scores(lead, diagnostico):
    # Potencial comercial: sinais indiretos de adequação, nunca estima orçamento.
    p=0; reasons=[]
    if lead.get('telefone') or lead.get('whatsapp'): p+=20; reasons.append('possui telefone cadastrado')
    if lead.get('cidade'): p+=10; reasons.append('localização identificada')
    if lead.get('nicho'): p+=10; reasons.append('segmento identificado')
    if lead.get('rating'):
        try:
            rating=float(str(lead['rating']).replace(',','.'))
            if rating>=4: p+=10
            elif rating>=3: p+=5
        except: pass
    if (lead.get('situacao_cadastral') or '').lower() in ('ativa','ativo'): p+=15; reasons.append('situação cadastral ativa informada')
    if lead.get('porte'): p+=5
    potential=min(100,p)
    # Oportunidade digital começa neutra; só pontua falhas efetivamente observadas.
    tech=diagnostico.get('tecnico') or {}
    d=0; gaps=[]
    if not lead.get('website'): d+=35; gaps.append('não foi informado um site')
    elif diagnostico.get('site_verificado'):
        if tech.get('site_abre') is False: d+=30; gaps.append('site não respondeu adequadamente nesta verificação')
        if tech.get('https') is False: d+=15; gaps.append('HTTPS não identificado')
        if tech.get('viewport_mobile') is False: d+=15; gaps.append('meta viewport não encontrada')
        if tech.get('titulo') is False: d+=10; gaps.append('título não encontrado')
        if tech.get('meta_description') is False: d+=10; gaps.append('meta description não encontrada')
        if tech.get('whatsapp') is False: d+=10; gaps.append('link de WhatsApp não encontrado no HTML')
        if tech.get('formulario') is False: d+=5; gaps.append('formulário não encontrado no HTML')
    else:
        gaps.append('site não pôde ser verificado; oportunidade digital inconclusiva')
    digital=min(100,d)
    # Recomendação baseada em sinais observados e catálogo configurável.
    if not lead.get('website'):
        service='Criação de sites'; reason='Não há site informado no cadastro. Confirmar com a empresa antes da abordagem.'
    elif tech.get('site_abre') is False or tech.get('https') is False or tech.get('viewport_mobile') is False:
        service='Reformulação de sites'; reason='A verificação técnica encontrou pontos que merecem revisão; validar manualmente antes de oferecer.'
    elif tech.get('whatsapp') is False or tech.get('formulario') is False:
        service='Reformulação de sites'; reason='Não foi localizado um caminho de contato no HTML analisado; pode haver outros canais fora da página inicial.'
    else:
        service='Postagem Otimizada'; reason='O site apresentou os itens técnicos verificados; avaliar conteúdo e canais sociais antes de recomendar.'
    return potential,digital,reasons,gaps,service,reason

# ─────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────
SECRET_KEY      = os.getenv("SECRET_KEY", "troca-isso-em-producao")
GROQ_API_KEY    = os.getenv("GROQ_API_KEY", "")
BAILEYS_URL     = os.getenv("BAILEYS_URL", "http://baileys:3000")
ALGORITHM       = "HS256"
TOKEN_EXP       = 24  # horas
DB_PATH         = os.getenv("DB_PATH", "/data/db.sqlite")
REDIS_URL       = os.getenv("REDIS_URL", "redis://redis:6379")
GROQ_API_URL    = "https://api.groq.com/openai/v1/chat/completions"
GATILHOS_PARADA_PADRAO = ["não quero", "nao quero", "para", "chega", "sai", "remove", "cancelar"]

# Modelos Groq em ordem de preferência (fallback automático)
GROQ_MODELOS_FALLBACK = [
    "openai/gpt-oss-20b",         # rapido e economico
    "openai/gpt-oss-120b",        # mais capaz
    # openai/gpt-oss-20b, openai/gpt-oss-120b e openai/gpt-oss-120b foram desligados pela Groq
]

# ─────────────────────────────────────────
#  BANCO
# ─────────────────────────────────────────
def get_conn_raw():
    return connect()

def get_db():
    conn = get_conn_raw()
    try:
        yield conn
    finally:
        conn.close()

def db_one(conn, sql, params=()):
    cur = conn.cursor()
    cur.execute(adapt_sql(sql), params)
    return cur.fetchone()

def db_all(conn, sql, params=()):
    cur = conn.cursor()
    cur.execute(adapt_sql(sql), params)
    return cur.fetchall()

def db_exec(conn, sql, params=()):
    cur = conn.cursor()
    cur.execute(adapt_sql(sql), params)
    try:
        row = cur.fetchone()
    except Exception:
        row = None
    conn.commit()
    return row


# Banco SQLite: cria tabelas e índices automaticamente no primeiro start.
init_db()

# --- USUARIO INICIAL VIA ENV (ADMIN_EMAIL / ADMIN_SENHA / ADMIN_NOME) ---
def seed_admin_user():
    email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    senha = os.getenv("ADMIN_SENHA", "")
    nome  = os.getenv("ADMIN_NOME", "Admin").strip() or "Admin"
    if not email or not senha:
        return
    import bcrypt as _bc
    conn = connect()
    try:
        conn.execute("INSERT OR IGNORE INTO planos (nome) VALUES ('Free')")
        plano = conn.execute("SELECT id FROM planos WHERE nome='Free' LIMIT 1").fetchone()
        plano_id = plano[0] if plano else None
        h = _bc.hashpw(senha.encode(), _bc.gensalt()).decode()
        existe = conn.execute("SELECT id FROM usuarios WHERE lower(email)=?", (email,)).fetchone()
        if existe:
            conn.execute("UPDATE usuarios SET senha_hash=?, ativo=1 WHERE id=?", (h, existe[0]))
        else:
            conn.execute("INSERT INTO usuarios (nome,email,senha_hash,plano_id) VALUES (?,?,?,?)", (nome, email, h, plano_id))
        conn.commit()
        print(f"[seed] usuario admin pronto: {email}", flush=True)
    finally:
        conn.close()

seed_admin_user()

# --- MIGRACAO: troca modelos Groq desligados por modelos ativos ---
def migrar_modelos_groq():
    conn = connect()
    try:
        trocas = {"llama-3.1-8b-instant": "openai/gpt-oss-20b",
                  "llama-3.3-70b-versatile": "openai/gpt-oss-120b",
                  "gemma2-9b-it": "openai/gpt-oss-20b"}
        for velho, novo in trocas.items():
            conn.execute("UPDATE ai_config SET modelo=? WHERE modelo=?", (novo, velho))
            conn.execute("UPDATE prospector_settings SET modelo_economico=? WHERE modelo_economico=?", (novo, velho))
            conn.execute("UPDATE prospector_settings SET modelo_avancado=? WHERE modelo_avancado=?", (novo, velho))
        conn.commit()
    except Exception as e:
        print(f"[migracao modelos] {e}", flush=True)
    finally:
        conn.close()

migrar_modelos_groq()

# ─────────────────────────────────────────
#  AUTH HELPERS
# ─────────────────────────────────────────
security = HTTPBearer()

def criar_token(user_id: int, email: str) -> str:
    payload = {
        "sub": str(user_id),
        "email": email,
        "exp": datetime.utcnow() + timedelta(hours=TOKEN_EXP)
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)

def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(security),
    conn=Depends(get_db)
):
    try:
        payload = jwt.decode(creds.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload["sub"])
    except Exception:
        raise HTTPException(status_code=401, detail="Token inválido")
    user = db_one(conn, "SELECT * FROM usuarios WHERE id = %s AND ativo = TRUE", (user_id,))
    if not user:
        raise HTTPException(status_code=401, detail="Usuário não encontrado")
    return dict(user)

# ─────────────────────────────────────────
#  SCHEMAS
# ─────────────────────────────────────────
class LoginBody(BaseModel):
    email: str
    senha: str

class RegisterBody(BaseModel):
    nome: str
    email: str
    senha: str

class AIConfigBody(BaseModel):
    persona_nome: Optional[str] = "Assistente"
    prompt_sistema: Optional[str] = None
    temperatura: Optional[float] = 0.7
    modelo: Optional[str] = "openai/gpt-oss-20b"
    produto_nome: Optional[str] = None
    produto_descricao: Optional[str] = None
    produto_preco: Optional[str] = None
    midia_abertura_url: Optional[str] = None
    midia_abertura_tipo: Optional[str] = None
    midia_abertura_caption: Optional[str] = None
    midia_fechamento_url: Optional[str] = None
    midia_fechamento_tipo: Optional[str] = None
    midia_fechamento_caption: Optional[str] = None
    gatilhos_parada: Optional[str] = None
    horario_inicio: Optional[str] = "08:00"
    horario_fim: Optional[str] = "18:00"
    delay_mensagens: Optional[int] = 3
    max_followups: Optional[int] = 2
    intervalo_followup: Optional[int] = 24

class ContactBody(BaseModel):
    nome: str
    telefone: str
    empresa: Optional[str] = None
    cargo: Optional[str] = None
    notas: Optional[str] = None

class ContactStatusBody(BaseModel):
    status: str

class CampaignBody(BaseModel):
    nome: str
    velocidade: Optional[int] = 60
    contact_ids: Optional[list[int]] = []

class GroqKeyBody(BaseModel):
    groq_key: Optional[str] = None
    usar_ia_propria: bool = False

class ConversationModoBody(BaseModel):
    modo: str  # 'ia' ou 'manual'

class SendMessageBody(BaseModel):
    conversation_id: int
    content: str
    midia_url: Optional[str] = None
    midia_tipo: Optional[str] = None


# ─────────────────────────────────────────
#  IA — helpers
# ─────────────────────────────────────────
def get_groq_key(usuario: dict) -> str:
    if usuario.get("usar_ia_propria") and usuario.get("groq_key"):
        return usuario["groq_key"]
    return GROQ_API_KEY

def checar_gatilho_parada(texto: str, gatilhos_str: str) -> bool:
    texto_lower = texto.lower()
    gatilhos = GATILHOS_PARADA_PADRAO[:]
    if gatilhos_str:
        gatilhos += [g.strip().lower() for g in gatilhos_str.split(",")]
    return any(g in texto_lower for g in gatilhos)

def checar_pedido_responsavel(texto: str) -> bool:
    sinais = ["responsável", "responsavel", "decisor", "quem decide", "falar com"]
    return any(s in texto.lower() for s in sinais)

def checar_telefone_na_resposta(texto: str):
    match = re.search(r"(\+?\d[\d\s\-\(\)]{8,15}\d)", texto)
    return match.group(1).strip() if match else None

def montar_system_prompt(cfg: dict, usuario: dict) -> str:
    persona   = cfg.get("persona_nome") or "Assistente"
    produto   = cfg.get("produto_nome") or "nosso serviço"
    descricao = cfg.get("produto_descricao") or ""
    preco     = cfg.get("produto_preco") or ""
    prompt    = cfg.get("prompt_sistema") or ""

    base = f"""Você é {persona}, assistente de vendas especialista.
Seu objetivo é prospectar clientes e vender: {produto}.
{f'Descrição: {descricao}' if descricao else ''}
{f'Preço: {preco}' if preco else ''}

Instruções importantes:
- Seja natural, humano e objetivo
- Se a pessoa não for o decisor/responsável, pergunte educadamente pelo número ou nome do responsável
- Se identificar interesse real, aprofunde a conversa e tente fechar
- Seja breve nas mensagens (máximo 3 parágrafos)
- Nunca mande listas longas ou textos enormes
- Se a pessoa pedir para parar, agradeça e encerre
- Use APENAS as informações que foram fornecidas acima. Se algum dado não estiver disponível, simplesmente não o mencione. NUNCA use colchetes, placeholders ou termos como [nome da empresa], [produto], [valor] — se não tiver a informação, ignore esse ponto na conversa.

{prompt}"""
    return base.strip()

def _groq_payload(m: str, messages: list, temperatura, max_saida: int, simples: bool = False) -> dict:
    """Monta o payload. Modelos gpt-oss sao de raciocinio: parte do limite de tokens
    e gasta pensando, entao usamos max_completion_tokens com folga e reasoning_effort baixo."""
    p = {"model": m, "temperature": float(temperatura or 0.7), "messages": messages}
    if m.startswith("openai/gpt-oss") and not simples:
        p["max_completion_tokens"] = max(int(max_saida), 1500)
        p["reasoning_effort"] = "low"
    else:
        p["max_tokens"] = int(max_saida)
    return p

async def _groq_completar(client, headers: dict, m: str, messages: list, temperatura, max_saida: int, rotulo: str = "") -> str:
    """Chama um modelo. Devolve texto NAO vazio ou levanta excecao (para cair no proximo modelo)."""
    for simples in (False, True):   # 2a tentativa: sem parametros opcionais, caso a Groq rejeite algum
        payload = _groq_payload(m, messages, temperatura, max_saida, simples)
        resp = await client.post(GROQ_API_URL, headers=headers, json=payload)
        if resp.status_code == 400 and not simples:
            try:
                msg_erro = resp.json().get("error", {}).get("message", "")
            except Exception:
                msg_erro = resp.text[:200]
            print(f"⚠️ {rotulo}Modelo {m} retornou 400: {msg_erro} — repetindo sem parametros opcionais")
            continue
        resp.raise_for_status()
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        texto = ((choice.get("message") or {}).get("content") or "").strip()
        if not texto:
            usage = (data.get("usage") or {}).get("completion_tokens_details") or {}
            raise ValueError(f"resposta vazia (finish_reason={choice.get('finish_reason')}, reasoning_tokens={usage.get('reasoning_tokens')})")
        return texto
    raise ValueError("Groq rejeitou o payload (400)")

async def chamar_groq(system_prompt: str, historico: list, groq_key: str, temperatura: float, modelo: str) -> str:
    messages = [{"role": "system", "content": system_prompt}]
    for msg in historico[-10:]:
        role = "assistant" if msg["role"] == "assistant" else "user"
        messages.append({"role": role, "content": msg["content"] or ""})

    headers = {"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"}

    modelos_para_tentar = []
    if modelo:
        modelos_para_tentar.append(modelo)
    for m in GROQ_MODELOS_FALLBACK:
        if m not in modelos_para_tentar:
            modelos_para_tentar.append(m)

    ultimo_erro = None
    async with httpx.AsyncClient(timeout=45) as client:
        for m in modelos_para_tentar:
            try:
                texto = await _groq_completar(client, headers, m, messages, temperatura, 500)
                if m != modelo:
                    print(f"✅ Usando modelo fallback: {m}")
                return texto
            except Exception as e:
                print(f"⚠️ Modelo {m} falhou: {e} — tentando próximo...")
                ultimo_erro = str(e)
                continue

    raise Exception(f"Todos os modelos Groq falharam. Último erro: {ultimo_erro}")

async def enviar_whatsapp(numero: str, texto: str = None, midia_url: str = None, midia_tipo: str = None, caption: str = None):
    payload = {"number": numero, "message": texto or caption or "", "useFullJid": True}
    if midia_url:
        if midia_tipo == "video":
            payload["videoUrl"] = midia_url
        else:
            payload["imageUrl"] = midia_url
    if not (payload["message"] or "").strip() and not midia_url:
        raise ValueError("enviar_whatsapp: mensagem vazia — envio abortado")
    async with httpx.AsyncClient(timeout=45) as client:
        r = await client.post(f"{BAILEYS_URL}/disparar", json=payload)
        if r.status_code >= 400:
            raise RuntimeError(f"Baileys /disparar retornou {r.status_code}: {r.text[:200]}")

# ─────────────────────────────────────────
#  IA — processador de mensagens (ex ia.py)
# ─────────────────────────────────────────
async def processar_mensagem(payload: dict, conn):
    print(f"📨 Webhook recebido: {json.dumps({k: v for k, v in payload.items() if k != 'image'})}")

    usuario_id = payload.get("usuario_id")
    jid        = payload.get("remoteJid", "")
    texto      = payload.get("text", "") or ""
    from_me    = payload.get("fromMe", False)

    if from_me:
        print("⏭️  Ignorando mensagem própria (fromMe=True)")
        return
    if not texto:
        print("⏭️  Ignorando mensagem sem texto")
        return
    if not usuario_id:
        print(f"🔴 ERRO CRÍTICO: usuario_id ausente no payload! Chaves recebidas: {list(payload.keys())}")
        return

    # ── Resolução de LID → telefone real ─────────────────────────────────
    # O WhatsApp pode entregar a resposta como "<digitos>@lid", que NÃO é o telefone.
    # Prioridade: telefone resolvido pelo Baileys (phoneJid) → tabela lid_map → LID cru.
    lid_original = payload.get("lid") or (jid if jid.endswith("@lid") else "")
    phone_jid    = payload.get("phoneJid") or ""
    if phone_jid.endswith("@s.whatsapp.net"):
        jid = phone_jid
        if lid_original:
            try:
                db_exec(conn, "INSERT INTO lid_map (usuario_id, lid, telefone) VALUES (%s,%s,%s) ON CONFLICT(usuario_id, lid) DO UPDATE SET telefone=excluded.telefone",
                        (usuario_id, lid_original, re.sub(r"\D", "", phone_jid)))
            except Exception as e:
                print(f"⚠️ Falha ao gravar lid_map: {e}")
    elif jid.endswith("@lid"):
        mapa = db_one(conn, "SELECT telefone FROM lid_map WHERE usuario_id=%s AND lid=%s", (usuario_id, jid))
        if mapa:
            print(f"🔄 LID resolvido (lid_map): {jid} → {mapa['telefone']}")
            jid = f"{mapa['telefone']}@s.whatsapp.net"

    # Mantém o JID completo para envio correto (@lid ou @s.whatsapp.net)
    # O número puro é usado para buscas no banco (ignora sufixo @lid/@s.whatsapp.net)
    numero = jid  # envia o JID completo ao Baileys
    numero_puro = re.sub(r"@.*", "", jid)

    # Normaliza: remove prefixo "1" de números BR com 13 dígitos (ex: 5511... vs 55011...)
    # O WhatsApp às vezes envia "1" extra antes do DDD para números BR
    numero_puro_normalizado = numero_puro
    if len(numero_puro) == 13 and numero_puro.startswith("1"):
        numero_puro_normalizado = numero_puro[1:]  # 119516088529026 → 19516088529026

    usuario = db_one(conn, "SELECT * FROM usuarios WHERE id = %s", (usuario_id,))
    if not usuario:
        print(f"🔴 usuario_id={usuario_id} não encontrado no banco")
        return
    usuario = dict(usuario)

    # ── Módulo Salesforce (opt-in, isolado em salesforce.py) ─────────────────
    # Só age com SALESFORCE_ENABLED=1, mensagem autenticada pelo Baileys e número autorizado
    # que ativou com !salesforce. Em qualquer outro caso (ou falha), segue o chatbot normal.
    try:
        import salesforce as _salesforce
        if await _salesforce.tratar_mensagem(
                numero_puro=numero_puro, jid=jid, texto=texto,
                autenticado=bool(payload.get("_sf_autenticado")),
                groq_key=get_groq_key(usuario)):
            return
    except Exception as e:
        print(f"⚠️ Módulo Salesforce indisponível, seguindo fluxo normal: {e}")

    cfg = db_one(conn, "SELECT * FROM ai_config WHERE usuario_id = %s", (usuario_id,))
    if not cfg:
        print(f"🔴 ai_config não encontrada para usuario_id={usuario_id}")
        return
    cfg = dict(cfg)

    # Verifica horário de funcionamento (usa TZ do sistema; configure TZ=America/Sao_Paulo no container)
    agora = datetime.now().time()
    try:
        h_ini_raw = cfg.get("horario_inicio")
        h_fim_raw = cfg.get("horario_fim")
        h_ini = h_ini_raw if isinstance(h_ini_raw, time) else time.fromisoformat(str(h_ini_raw or "08:00"))
        h_fim = h_fim_raw if isinstance(h_fim_raw, time) else time.fromisoformat(str(h_fim_raw or "18:00"))
        if RESPEITAR_HORARIO and not (h_ini <= agora <= h_fim):
            print(f"⏰ Fora do horário ({h_ini}–{h_fim}), agora={agora} — ignorando")
            return
    except Exception as e:
        print(f"⚠️  Erro ao verificar horário: {e} — continuando sem restrição")

    # Busca conversa existente pelo número puro (últimos 9 dígitos),
    # ignorando variações de sufixo (@lid vs @s.whatsapp.net) e prefixo "1" extra do WhatsApp.
    # Ex: "119516088529026@lid" e "5511951608852@s.whatsapp.net" têm os mesmos 9 dígitos finais.
    sufixo_busca = numero_puro_normalizado[-9:]
    conv = db_one(conn,
        "SELECT * FROM conversations WHERE usuario_id=%s AND regexp_replace(jid, '@.*', '') LIKE %s ORDER BY criado_em DESC LIMIT 1",
        (usuario_id, f"%{sufixo_busca}"))

    # Fallback: busca pelo JID exato (cobre @lid com dígitos completamente diferentes)
    if not conv:
        conv = db_one(conn,
            "SELECT * FROM conversations WHERE usuario_id=%s AND jid=%s ORDER BY criado_em DESC LIMIT 1",
            (usuario_id, jid))

    if not conv:
        print(f"🆕 Nova conversa para {numero_puro} (normalizado: {numero_puro_normalizado})")
        # Busca contato pelos 9 dígitos finais
        contact = db_one(conn, "SELECT id FROM contacts WHERE usuario_id=%s AND telefone LIKE %s", (usuario_id, f"%{sufixo_busca}%"))
        # Fallback: busca pelo pushName (cobre @lid cujos dígitos não batem com nenhum telefone cadastrado)
        if not contact:
            push_name = payload.get("pushName", "")
            if push_name:
                contact = db_one(conn, "SELECT id FROM contacts WHERE usuario_id=%s AND (nome ILIKE %s OR empresa ILIKE %s)", (usuario_id, f"%{push_name}%", f"%{push_name}%"))
                if contact:
                    print(f"✅ Contato encontrado pelo pushName '{push_name}'")
        # Fallback p/ LID não resolvido: se houver EXATAMENTE UMA conversa nossa aguardando
        # resposta (sem nenhuma msg do contato) nas últimas 48h, assume que é ela.
        # Desligado por padrão (risco de associar um desconhecido). Ative com LID_FALLBACK_UNICO=1.
        if not contact and jid.endswith("@lid") and os.getenv("LID_FALLBACK_UNICO") == "1":
            pend = db_all(conn,
                "SELECT c.id AS conv_id, c.contact_id, c.jid FROM conversations c "
                "WHERE c.usuario_id=%s AND c.status='ativa' AND c.contact_id IS NOT NULL "
                "AND c.criado_em >= datetime('now','-48 hours') "
                "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=c.id AND m.role='user')",
                (usuario_id,))
            if len(pend) == 1:
                p0 = dict(pend[0])
                print(f"🧩 LID {jid} associado à única conversa pendente (conv={p0['conv_id']})")
                tel = re.sub(r"@.*", "", p0["jid"] or "")
                if tel:
                    try:
                        db_exec(conn, "INSERT INTO lid_map (usuario_id, lid, telefone) VALUES (%s,%s,%s) ON CONFLICT(usuario_id, lid) DO UPDATE SET telefone=excluded.telefone", (usuario_id, jid, tel))
                    except Exception as e:
                        print(f"⚠️ Falha ao gravar lid_map: {e}")
                    jid = p0["jid"]; numero = jid; numero_puro = tel
                contact = {"id": p0["contact_id"]}
            elif len(pend) > 1:
                print(f"⚠️ LID {jid}: {len(pend)} conversas pendentes — ambíguo, não associado")
        contact_id = contact["id"] if contact else None
        # Se o contato não existe na base, ignora completamente — IA não responde desconhecidos
        if not contact_id:
            print(f"🚫 Contato {numero_puro} (jid={jid}, pushName={payload.get('pushName','')!r}) não está na base do sistema — ignorando mensagem")
            return
        conv = db_exec(conn,
            "INSERT INTO conversations (usuario_id, contact_id, jid, status, modo) VALUES (%s,%s,%s,'ativa','ia') RETURNING *",
            (usuario_id, contact_id, jid))
    else:
        print(f"♻️  Conversa existente id={conv['id']} para {numero_puro}")
        # Atualiza o JID caso tenha mudado de @lid para @s.whatsapp.net ou vice-versa
        if conv["jid"] != jid and not (jid.endswith("@lid") and (conv["jid"] or "").endswith("@s.whatsapp.net")):
            print(f"🔄 JID atualizado: {conv['jid']} → {jid}")
            db_exec(conn, "UPDATE conversations SET jid=%s WHERE id=%s", (jid, conv["id"]))
    conv = dict(conv)
    if jid.endswith("@lid") and (conv.get("jid") or "").endswith("@s.whatsapp.net"):
        numero = conv["jid"]   # responde no telefone real, não no LID

    db_exec(conn,
        "INSERT INTO messages (conversation_id, role, content) VALUES (%s,'user',%s)",
        (conv["id"], texto))
    tnorm = texto.lower()
    if any(k in tnorm for k in ["orçamento", "orcamento", "quanto custa", "valor", "preço", "preco", "contratar", "proposta"]):
        classificacao = "quente"
    elif any(k in tnorm for k in ["interesse", "como funciona", "me explica", "tenho interesse", "mais informações", "mais informacoes"]):
        classificacao = "morno"
    else:
        classificacao = "frio"
    db_exec(conn, "UPDATE conversations SET classificacao=%s, atualizado_em=CURRENT_TIMESTAMP WHERE id=%s", (classificacao, conv["id"]))
    print(f"💬 Mensagem salva. conv={conv['id']} classificação={classificacao} texto='{texto[:60]}'")

    if checar_gatilho_parada(texto, cfg.get("gatilhos_parada", "")):
        print(f"🛑 Gatilho de parada detectado para {numero_puro}")
        telefone_optout = re.sub(r"\D", "", numero_puro_normalizado)
        db_exec(conn,"INSERT INTO global_suppression(telefone,motivo,origem) VALUES(%s,'opt_out','resposta_whatsapp') ON CONFLICT(telefone) DO NOTHING",(telefone_optout,))
        db_exec(conn,"INSERT INTO whatsapp_suppression(usuario_id,telefone,motivo) VALUES(%s,%s,'pedido_de_parada') ON CONFLICT(usuario_id,telefone) DO NOTHING",(usuario_id,telefone_optout))
        db_exec(conn,"UPDATE conversations SET classificacao='desqualificado' WHERE id=%s",(conv["id"],))
        db_exec(conn,
            "UPDATE conversations SET status='encerrada', atualizado_em=NOW() WHERE id=%s",
            (conv["id"],))
        db_exec(conn,
            "UPDATE contacts SET status='perdido', atualizado_em=NOW() WHERE usuario_id=%s AND telefone LIKE %s",
            (usuario_id, f"%{numero_puro[-9:]}%"))
        telefone_bloqueio = re.sub(r"\D", "", numero_puro)
        db_exec(conn,"UPDATE followups SET enviado=TRUE,enviado_em=NOW() WHERE conversation_id=%s AND enviado=FALSE",(conv["id"],))
        return

    db_exec(conn,"UPDATE followups SET enviado=TRUE,enviado_em=NOW() WHERE conversation_id=%s AND enviado=FALSE",(conv["id"],))
    pedido_humano = any(term in texto.lower() for term in ("falar com atendente", "falar com uma pessoa", "falar com humano", "atendimento humano", "quero falar com você", "quero falar com voce", "falar com alguém", "falar com alguem", "me liga", "quero uma ligação", "quero uma ligacao"))
    if pedido_humano:
        db_exec(conn,"UPDATE conversations SET modo='manual',classificacao='quente',atualizado_em=NOW() WHERE id=%s",(conv["id"],))
        db_exec(conn,"UPDATE followups SET enviado=TRUE,enviado_em=NOW() WHERE conversation_id=%s AND enviado=FALSE",(conv["id"],))
        print(f"🙋 Conversa {conv['id']} transferida para atendimento manual por solicitação do contato")
        return

    if conv.get("modo") == "manual":
        db_exec(conn,"UPDATE conversations SET classificacao='morno',atualizado_em=NOW() WHERE id=%s",(conv["id"],))
        print(f"👤 Conversa {conv['id']} em modo manual — IA pausada")
        return

    # Qualificação heurística inicial sem consumir tokens; a IA conversacional continua atendendo.
    lower_text=texto.lower()
    if any(term in lower_text for term in ("orçamento","orcamento","proposta","contratar","quero fazer","quanto custa","preço","preco")):
        db_exec(conn,"UPDATE conversations SET classificacao='quente' WHERE id=%s",(conv["id"],))
    elif any(term in lower_text for term in ("interessante","me explica","como funciona","mais informações","mais informacoes")):
        db_exec(conn,"UPDATE conversations SET classificacao='morno' WHERE id=%s",(conv["id"],))
    else:
        db_exec(conn,"UPDATE conversations SET classificacao='frio' WHERE id=%s",(conv["id"],))
    db_exec(conn,"UPDATE followups SET enviado=TRUE,enviado_em=NOW() WHERE conversation_id=%s AND enviado=FALSE",(conv["id"],))

    ultima_nossa = db_one(conn,
        "SELECT content FROM messages WHERE conversation_id=%s AND role='assistant' ORDER BY timestamp DESC LIMIT 1",
        (conv["id"],))
    if ultima_nossa and checar_pedido_responsavel(ultima_nossa["content"] or ""):
        tel_resp = checar_telefone_na_resposta(texto)
        if tel_resp:
            db_exec(conn,
                "UPDATE contacts SET responsavel_telefone=%s, atualizado_em=NOW() WHERE usuario_id=%s AND telefone LIKE %s",
                (tel_resp, usuario_id, f"%{numero_puro[-9:]}%"))
            db_exec(conn,
                "INSERT INTO contacts (usuario_id, nome, telefone, notas, status) VALUES (%s,%s,%s,%s,'pendente') ON CONFLICT DO NOTHING",
                (usuario_id, "Responsável via " + numero_puro, tel_resp, f"Indicado por {numero_puro}"))

    historico = db_all(conn,
        "SELECT role, content FROM messages WHERE conversation_id=%s ORDER BY timestamp ASC",
        (conv["id"],))
    historico = [dict(h) for h in historico]

    groq_key      = get_groq_key(usuario)
    system_prompt = montar_system_prompt(cfg, usuario)
    temperatura   = float(cfg.get("temperatura") or 0.7)
    modelo        = cfg.get("modelo") or "openai/gpt-oss-20b"

    print(f"🤖 Chamando Groq modelo={modelo} conv={conv['id']}")
    try:
        resposta = await chamar_groq(system_prompt, historico, groq_key, temperatura, modelo)
        print(f"✅ Groq respondeu: '{resposta[:60]}'")
    except Exception as e:
        print(f"🔴 Erro Groq conv={conv['id']}: {e}")
        return

    delay = int(cfg.get("delay_mensagens") or 3)
    await asyncio.sleep(min(delay, 10))

    try:
        await enviar_whatsapp(numero, texto=resposta)
    except Exception as e:
        print(f"⚠️ Timeout/erro ao enviar resposta IA para {numero}: {e}")
        return

    db_exec(conn,
        "INSERT INTO messages (conversation_id, role, content) VALUES (%s,'assistant',%s)",
        (conv["id"], resposta))
    db_exec(conn,
        "UPDATE conversations SET atualizado_em=NOW() WHERE id=%s",
        (conv["id"],))

    sinais_interesse = ["quero", "interesse", "como funciona", "valor", "preço", "quanto custa", "me conta mais"]
    if any(s in texto.lower() for s in sinais_interesse):
        midia_url  = cfg.get("midia_fechamento_url")
        midia_tipo = cfg.get("midia_fechamento_tipo")
        caption    = cfg.get("midia_fechamento_caption")
        if midia_url:
            await asyncio.sleep(2)
            await enviar_whatsapp(numero, midia_url=midia_url, midia_tipo=midia_tipo, caption=caption)

    hoje = date.today()
    db_exec(conn, """
        INSERT INTO analytics_daily (usuario_id, data, msgs_enviadas, msgs_recebidas)
        VALUES (%s, %s, 1, 1)
        ON CONFLICT (usuario_id, data) DO UPDATE SET
            msgs_enviadas  = analytics_daily.msgs_enviadas  + 1,
            msgs_recebidas = analytics_daily.msgs_recebidas + 1
    """, (usuario_id, hoje))

# ─────────────────────────────────────────
#  FILA — workers (ex fila.py)
# ─────────────────────────────────────────
async def gerar_mensagem_abertura(cfg: dict, contato: dict, groq_key: str) -> str:
    nome    = contato.get("nome") or "prezado"
    empresa = contato.get("empresa") or ""
    produto = cfg.get("produto_nome") or "nosso serviço"
    persona = cfg.get("persona_nome") or "Assistente"
    prompt  = cfg.get("prompt_sistema") or ""

    system = f"""Você é {persona}, especialista em vendas.
{prompt}
Crie uma PRIMEIRA mensagem de prospecção no WhatsApp para {nome}{f' da empresa {empresa}' if empresa else ''}.
Ofereça: {produto}
Regras: seja natural, curto (máx 3 linhas), não pareça spam, personalize pelo nome/empresa."""

    modelo_cfg = cfg.get("modelo") or "openai/gpt-oss-20b"
    modelos_para_tentar = [modelo_cfg]
    for m in GROQ_MODELOS_FALLBACK:
        if m not in modelos_para_tentar:
            modelos_para_tentar.append(m)

    headers = {"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"}
    messages = [
        {"role": "system", "content": system},
        {"role": "user",   "content": "Gere a mensagem de abertura agora. Responda somente com o texto da mensagem."}
    ]
    ultimo_erro = None

    async with httpx.AsyncClient(timeout=45) as client:
        for m in modelos_para_tentar:
            try:
                texto = await _groq_completar(client, headers, m, messages, cfg.get("temperatura"), 300, "[abertura] ")
                if m != modelo_cfg:
                    print(f"✅ [abertura] Usando modelo fallback: {m}")
                return texto
            except Exception as e:
                print(f"⚠️ [abertura] Modelo {m} falhou: {e} — tentando próximo...")
                ultimo_erro = str(e)
                continue

    raise Exception(f"[abertura] Todos os modelos Groq falharam. Último erro: {ultimo_erro}")


async def processar_contato_campanha(campaign_id: int, contact_id: int, usuario_id: int):
    print(f"🚀 Processando campaign={campaign_id} contact={contact_id} usuario={usuario_id}")
    conn = get_conn_raw()
    try:
        usuario = dict(db_one(conn, "SELECT * FROM usuarios WHERE id=%s", (usuario_id,)))
        cfg     = dict(db_one(conn, "SELECT * FROM ai_config WHERE usuario_id=%s", (usuario_id,)) or {})
        contato = dict(db_one(conn, "SELECT * FROM contacts WHERE id=%s", (contact_id,)) or {})

        print(f"📋 contato={contato.get('nome')} cfg={bool(cfg)}")

        if not contato or not cfg:
            print("⚠️ Contato ou config vazio — abortando")
            return
        campanha = db_one(conn, "SELECT status FROM campaigns WHERE id=%s AND usuario_id=%s", (campaign_id, usuario_id))
        if not campanha or campanha["status"] != "ativa":
            print("⏸️ Campanha pausada/inexistente — envio cancelado; item permanece pendente")
            return
        item_campanha = db_one(conn,"SELECT status FROM campaign_contacts WHERE campaign_id=%s AND contact_id=%s",(campaign_id,contact_id))
        if not item_campanha or item_campanha["status"] != "pendente":
            print("⏭️ Item da campanha já processado ou não está pendente")
            return
        numero_check = re.sub(r"\D", "", contato.get("telefone") or "")
        blocked = db_one(conn, "SELECT id FROM whatsapp_suppression WHERE usuario_id=%s AND (telefone=%s OR telefone LIKE %s) LIMIT 1", (usuario_id, numero_check, f"%{numero_check[-9:]}%"))
        global_blocked = db_one(conn, "SELECT id FROM global_suppression WHERE telefone=%s OR telefone LIKE %s LIMIT 1", (numero_check, f"%{numero_check[-9:]}%"))
        if blocked or global_blocked:
            db_exec(conn, "UPDATE campaign_contacts SET status='bloqueado' WHERE campaign_id=%s AND contact_id=%s", (campaign_id, contact_id))
            print("🚫 Contato está na lista de supressão")
            return

        agora = datetime.now().time()
        try:
            h_ini_raw = cfg.get("horario_inicio") or "08:00"
            h_fim_raw = cfg.get("horario_fim") or "18:00"
            if isinstance(h_ini_raw, timedelta):
                h_ini = (datetime.min + h_ini_raw).time()
            elif isinstance(h_ini_raw, time):
                h_ini = h_ini_raw
            else:
                h_ini = time.fromisoformat(str(h_ini_raw))
            if isinstance(h_fim_raw, timedelta):
                h_fim = (datetime.min + h_fim_raw).time()
            elif isinstance(h_fim_raw, time):
                h_fim = h_fim_raw
            else:
                h_fim = time.fromisoformat(str(h_fim_raw))
            print(f"🕐 agora={agora} janela={h_ini}-{h_fim}")
            if RESPEITAR_HORARIO and not (h_ini <= agora <= h_fim):
                print("⏰ Fora do horário — contato volta para a fila")
                redis_retry = await aioredis.from_url(REDIS_URL)
                await redis_retry.rpush("fila_campanha", json.dumps({"campaign_id":campaign_id,"contact_id":contact_id,"usuario_id":usuario_id,"velocidade":60}))
                await redis_retry.aclose()
                return
        except Exception as e:
            print(f"⚠️ Erro horário: {e}")

        claim = conn.cursor()
        claim.execute("UPDATE campaign_contacts SET status='processando' WHERE campaign_id=? AND contact_id=? AND status='pendente'",(campaign_id,contact_id))
        if claim.rowcount == 0:
            conn.commit()
            return
        conn.commit()

        numero = contato["telefone"].strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "").replace("+", "")
        if not numero.startswith("55"):
            numero = "55" + numero
        print(f"📱 Número: {numero}")

        groq_key = usuario.get("groq_key") if usuario.get("usar_ia_propria") else GROQ_API_KEY
        print(f"🔑 Groq key ok: {bool(groq_key)}")

        jid = f"{numero}@s.whatsapp.net"
        sufixo = numero[-9:]

        # Verifica se já existe conversa ativa com este contato (evita reapresentação)
        conv_existente = db_one(conn,
            "SELECT * FROM conversations WHERE usuario_id=%s AND contact_id=%s AND status='ativa' ORDER BY criado_em DESC LIMIT 1",
            (usuario_id, contact_id))

        if conv_existente:
            conv_existente = dict(conv_existente)
            inbound_count=db_one(conn,"SELECT COUNT(*) AS total FROM messages WHERE conversation_id=%s AND role='user'",(conv_existente["id"],))
            if inbound_count and inbound_count["total"]>0:
                db_exec(conn,"UPDATE campaign_contacts SET status='respondido' WHERE campaign_id=%s AND contact_id=%s",(campaign_id,contact_id))
                print("⏭️ Campanha não enviada: o contato já respondeu anteriormente")
                return
            print(f"♻️ Conversa ativa já existe (id={conv_existente['id']}) — gerando continuação ao invés de apresentação")

            # Busca histórico e gera mensagem de continuação (não apresentação)
            historico = db_all(conn,
                "SELECT role, content FROM messages WHERE conversation_id=%s ORDER BY timestamp ASC",
                (conv_existente["id"],))
            historico = [dict(h) for h in historico]

            historico_cont = historico + [{"role": "user", "content": "[INSTRUÇÃO INTERNA: Retome o contato de forma natural e breve, sem se reapresentar. A pessoa já conhece você. Apenas dê continuidade à conversa.]"}]

            system_prompt = montar_system_prompt(cfg, usuario)
            temperatura   = float(cfg.get("temperatura") or 0.7)
            modelo        = cfg.get("modelo") or "openai/gpt-oss-20b"

            try:
                msg_cont = await chamar_groq(system_prompt, historico_cont, groq_key, temperatura, modelo)
            except Exception as e:
                print(f"⚠️ Erro ao gerar continuação: {e} — abortando envio")
                return

            campanha_atual=db_one(conn,"SELECT status FROM campaigns WHERE id=%s AND usuario_id=%s",(campaign_id,usuario_id))
            if not campanha_atual or campanha_atual["status"]!="ativa":
                db_exec(conn,"UPDATE campaign_contacts SET status='pendente' WHERE campaign_id=%s AND contact_id=%s AND status='processando'",(campaign_id,contact_id))
                return
            await enviar_whatsapp(numero, texto=msg_cont)
            db_exec(conn,
                "INSERT INTO messages (conversation_id, role, content) VALUES (%s,'assistant',%s)",
                (conv_existente["id"], msg_cont))
            db_exec(conn,
                "UPDATE campaigns SET enviados=enviados+1, atualizado_em=NOW() WHERE id=%s",
                (campaign_id,))
            db_exec(conn,
                "UPDATE campaign_contacts SET status='enviado', enviado_em=NOW() WHERE campaign_id=%s AND contact_id=%s",
                (campaign_id, contact_id))
            return

        # Sem conversa prévia — gera mensagem de abertura normal
        print("🤖 Gerando mensagem abertura...")
        msg_abertura = (await gerar_mensagem_abertura(cfg, contato, groq_key) or "").strip()
        if not msg_abertura:
            raise ValueError("IA devolveu mensagem de abertura vazia — envio abortado")
        print(f"✅ Mensagem: {msg_abertura[:60]}")

        print(f"📤 Enviando via Baileys...")
        campanha_atual=db_one(conn,"SELECT status FROM campaigns WHERE id=%s AND usuario_id=%s",(campaign_id,usuario_id))
        if not campanha_atual or campanha_atual["status"]!="ativa":
            db_exec(conn,"UPDATE campaign_contacts SET status='pendente' WHERE campaign_id=%s AND contact_id=%s AND status='processando'",(campaign_id,contact_id))
            return
        await enviar_whatsapp(numero, texto=msg_abertura)
        print("✅ Enviado!")

        if cfg.get("midia_abertura_url"):
            await asyncio.sleep(2)
            await enviar_whatsapp(
                numero,
                midia_url=cfg["midia_abertura_url"],
                midia_tipo=cfg.get("midia_abertura_tipo"),
                caption=cfg.get("midia_abertura_caption")
            )

        conv = db_exec(conn,
            "INSERT INTO conversations (usuario_id, contact_id, campaign_id, jid, status, modo) VALUES (%s,%s,%s,%s,'ativa','ia') RETURNING *",
            (usuario_id, contact_id, campaign_id, jid))

        db_exec(conn,
            "INSERT INTO messages (conversation_id, role, content) VALUES (%s,'assistant',%s)",
            (conv["id"], msg_abertura))

        db_exec(conn,
            "UPDATE contacts SET status='em_contato', atualizado_em=NOW() WHERE id=%s",
            (contact_id,))
        db_exec(conn,
            "UPDATE campaign_contacts SET status='enviado', enviado_em=NOW() WHERE campaign_id=%s AND contact_id=%s",
            (campaign_id, contact_id))
        db_exec(conn,
            "UPDATE campaigns SET enviados=enviados+1, atualizado_em=NOW() WHERE id=%s",
            (campaign_id,))

        max_fu     = int(cfg.get("max_followups") or 2)
        intervalo  = int(cfg.get("intervalo_followup") or 24)
        for i in range(1, max_fu + 1):
            agendado = datetime.now() + timedelta(hours=intervalo * i)
            db_exec(conn,
                "INSERT INTO followups (conversation_id, agendado_para) VALUES (%s,%s)",
                (conv["id"], agendado))

        hoje = date.today()
        db_exec(conn, """
            INSERT INTO analytics_daily (usuario_id, data, abordados, msgs_enviadas)
            VALUES (%s, %s, 1, 1)
            ON CONFLICT (usuario_id, data) DO UPDATE SET
                abordados     = analytics_daily.abordados     + 1,
                msgs_enviadas = analytics_daily.msgs_enviadas + 1
        """, (usuario_id, hoje))

    except Exception as e:
        print(f"Erro ao processar contato {contact_id}: {e}")
        try:
            db_exec(conn,"UPDATE campaign_contacts SET status='erro_envio' WHERE campaign_id=%s AND contact_id=%s AND status='processando'",(campaign_id,contact_id))
        except Exception:
            pass
    finally:
        conn.close()


async def enfileirar_campanha(campaign_id: int, usuario_id: int, velocidade: int, conn):
    redis = await aioredis.from_url(REDIS_URL)
    contatos = db_all(conn, """
        SELECT cc.contact_id FROM campaign_contacts cc
        WHERE cc.campaign_id=%s AND cc.status='pendente'
    """, (campaign_id,))

    for c in contatos:
        job = json.dumps({
            "campaign_id": campaign_id,
            "contact_id":  c["contact_id"],
            "usuario_id":  usuario_id,
            "velocidade":  velocidade
        })
        await redis.rpush("fila_campanha", job)

    await redis.aclose()
    return len(contatos)


async def worker_campanhas():
    redis = await aioredis.from_url(REDIS_URL)
    print("🔄 Worker de campanhas iniciado")
    while True:
        try:
            job = await redis.blpop("fila_campanha", timeout=15)
            if not job:
                continue
            data        = json.loads(job[1])
            campaign_id = data["campaign_id"]
            contact_id  = data["contact_id"]
            usuario_id  = data["usuario_id"]
            velocidade  = data.get("velocidade", 60)

            await processar_contato_campanha(campaign_id, contact_id, usuario_id)
            await asyncio.sleep(velocidade)

        except Exception as e:
            print(f"Erro no worker: {e}")
            await asyncio.sleep(5)


async def worker_followups():
    print("🔔 Worker de follow-ups iniciado")
    while True:
        conn = get_conn_raw()
        try:
            pendentes = db_all(conn, """
                SELECT f.*, c.jid, c.usuario_id, c.status as conv_status, c.modo as conv_modo
                FROM followups f
                JOIN conversations c ON c.id = f.conversation_id
                WHERE f.enviado = FALSE AND f.agendado_para <= NOW()
                ORDER BY f.agendado_para ASC
                LIMIT 20
            """)

            for fu in pendentes:
                fu      = dict(fu)

                # Se a conversa foi encerrada, cancela o follow-up silenciosamente
                if fu.get("conv_status") == "encerrada":
                    db_exec(conn, "UPDATE followups SET enviado=TRUE, enviado_em=NOW() WHERE id=%s", (fu["id"],))
                    print(f"⏭️ Follow-up {fu['id']} cancelado — conversa encerrada")
                    continue

                # Follow-up de prospecção só é permitido se a pessoa nunca respondeu.
                # Uma resposta seguida de mensagem da IA não reabre a sequência.
                inbound = db_one(conn, "SELECT COUNT(*) AS total FROM messages WHERE conversation_id=%s AND role='user'", (fu["conversation_id"],))
                manual = db_one(conn, "SELECT modo FROM conversations WHERE id=%s", (fu["conversation_id"],))
                if (inbound and inbound["total"] > 0) or (manual and manual["modo"] == "manual"):
                    db_exec(conn, "UPDATE followups SET enviado=TRUE, enviado_em=NOW() WHERE id=%s", (fu["id"],))
                    print(f"⏭️ Follow-up {fu['id']} cancelado — conversa já teve resposta ou foi assumida manualmente")
                    continue
                phone_digits = re.sub(r"\\D", "", fu.get("jid") or "")
                blocked = db_one(conn, "SELECT id FROM whatsapp_suppression WHERE usuario_id=%s AND telefone LIKE %s", (fu["usuario_id"], f"%{phone_digits[-9:]}%"))
                global_blocked = db_one(conn, "SELECT id FROM global_suppression WHERE telefone=%s OR telefone LIKE %s LIMIT 1", (phone_digits, f"%{phone_digits[-9:]}%"))
                if blocked or global_blocked:
                    db_exec(conn, "UPDATE followups SET enviado=TRUE, enviado_em=NOW() WHERE id=%s", (fu["id"],))
                    continue

                usuario = dict(db_one(conn, "SELECT * FROM usuarios WHERE id=%s", (fu["usuario_id"],)) or {})
                cfg     = dict(db_one(conn, "SELECT * FROM ai_config WHERE usuario_id=%s", (fu["usuario_id"],)) or {})

                if not cfg:
                    continue

                numero   = fu["jid"].replace("@s.whatsapp.net", "").replace("@lid", "")
                groq_key = usuario.get("groq_key") if usuario.get("usar_ia_propria") else GROQ_API_KEY

                # Busca histórico da conversa para gerar follow-up contextualizado
                historico = db_all(conn,
                    "SELECT role, content FROM messages WHERE conversation_id=%s ORDER BY timestamp ASC",
                    (fu["conversation_id"],))
                historico = [dict(h) for h in historico]

                # Gera follow-up com IA usando o histórico real da conversa
                try:
                    system_prompt = montar_system_prompt(cfg, usuario)
                    temperatura   = float(cfg.get("temperatura") or 0.7)
                    modelo        = cfg.get("modelo") or "openai/gpt-oss-20b"

                    # Adiciona instrução de follow-up no histórico sem alterar o system prompt
                    historico_fu = historico + [{"role": "user", "content": "[INSTRUÇÃO INTERNA: A pessoa não respondeu ainda. Mande um follow-up curto e natural, sem repetir a apresentação. Apenas retome o contato de forma leve, como se fosse uma mensagem humana.]"}]

                    msg_fu = await chamar_groq(system_prompt, historico_fu, groq_key, temperatura, modelo)
                    print(f"✅ Follow-up gerado para conv={fu['conversation_id']}: {msg_fu[:60]}")
                except Exception as e:
                    print(f"⚠️ Erro ao gerar follow-up com IA, usando mensagem padrão: {e}")
                    persona = cfg.get("persona_nome") or "Assistente"
                    produto = cfg.get("produto_nome") or "nosso serviço"
                    msg_fu  = f"Oi! Queria saber se você teve chance de pensar no que conversamos sobre {produto}. Posso te ajudar com alguma dúvida? 😊"

                try:
                    # Revalida imediatamente antes do envio para evitar corrida com resposta,
                    # transferência para atendimento manual ou pedido de opt-out.
                    estado = db_one(conn, "SELECT status, modo FROM conversations WHERE id=%s", (fu["conversation_id"],))
                    inbound_now = db_one(conn, "SELECT COUNT(*) AS total FROM messages WHERE conversation_id=%s AND role='user'", (fu["conversation_id"],))
                    blocked_now = db_one(conn, "SELECT id FROM whatsapp_suppression WHERE usuario_id=%s AND telefone LIKE %s", (fu["usuario_id"], f"%{phone_digits[-9:]}%"))
                    global_now = db_one(conn, "SELECT id FROM global_suppression WHERE telefone=%s OR telefone LIKE %s LIMIT 1", (phone_digits, f"%{phone_digits[-9:]}%"))
                    if (not estado or estado["status"] != "ativa" or estado["modo"] == "manual"
                        or (inbound_now and inbound_now["total"] > 0) or blocked_now or global_now):
                        db_exec(conn, "UPDATE followups SET enviado=TRUE, enviado_em=NOW() WHERE id=%s", (fu["id"],))
                        continue
                    await enviar_whatsapp(numero, texto=msg_fu)
                    db_exec(conn,
                        "INSERT INTO messages (conversation_id, role, content) VALUES (%s,'assistant',%s)",
                        (fu["conversation_id"], msg_fu))
                    db_exec(conn,
                        "UPDATE followups SET enviado=TRUE, enviado_em=NOW() WHERE id=%s",
                        (fu["id"],))
                except Exception as e:
                    print(f"Erro no follow-up {fu['id']}: {e}")

        except Exception as e:
            print(f"Erro no worker followup: {e}")
        finally:
            conn.close()

        await asyncio.sleep(60)

# ─────────────────────────────────────────
#  LIFESPAN — inicia workers junto com o app
# ─────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Sobe os dois workers em background ao iniciar o servidor
    task_camp = asyncio.create_task(worker_campanhas())
    task_fu   = asyncio.create_task(worker_followups())
    yield
    # Cancela ao encerrar
    task_camp.cancel()
    task_fu.cancel()

# ─────────────────────────────────────────
#  APP
# ─────────────────────────────────────────
app = FastAPI(title="Prospector IA", version="1.0.0", lifespan=lifespan)

# Charlie's English: rotas adicionais e isoladas; não substituem rotas do Prospector.
from charlie import router as charlie_router
app.include_router(charlie_router)

# Salesforce CRM: módulo opcional e isolado (só age com SALESFORCE_ENABLED=1).
try:
    from salesforce import router as salesforce_router
    app.include_router(salesforce_router)
except Exception as _e:
    print(f"⚠️ Módulo Salesforce não carregado: {_e}")


# ── Origens permitidas (CORS) ──────────────────────────────────────────────
# Adicione aqui qualquer novo domínio/subdomínio que precise acessar a API.
_ALLOWED_ORIGINS = [
    "https://speedio.leanttro.com",
    "https://jobi.leanttro.com",
    "https://kard.leanttro.com",
    "https://leanttro.com",
    "https://www.leanttro.com",
    "https://admin.leanttro.com",
    # Desenvolvimento local — remova em produção se quiser restringir
    "http://localhost:3000",
    "http://localhost:5173",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─────────────────────────────────────────
#  AUTH ROUTES
# ─────────────────────────────────────────
@app.post("/auth/register")
def register(body: RegisterBody, conn=Depends(get_db)):
    existe = db_one(conn, "SELECT id FROM usuarios WHERE email = %s", (body.email,))
    if existe:
        raise HTTPException(400, "Email já cadastrado")
    plano      = db_one(conn, "SELECT id FROM planos WHERE nome = 'Free' LIMIT 1")
    senha_hash = bcrypt.hashpw(body.senha.encode(), bcrypt.gensalt()).decode()
    user = db_exec(conn,
        "INSERT INTO usuarios (nome, email, senha_hash, plano_id) VALUES (%s,%s,%s,%s) RETURNING id, nome, email",
        (body.nome, body.email, senha_hash, plano["id"] if plano else None))
    token = criar_token(user["id"], user["email"])
    return {"token": token, "user": dict(user)}

@app.post("/auth/login")
def login(body: LoginBody, conn=Depends(get_db)):
    user = db_one(conn, "SELECT * FROM usuarios WHERE email = %s AND ativo = TRUE", (body.email,))
    if not user:
        raise HTTPException(401, "Credenciais inválidas")
    if not bcrypt.checkpw(body.senha.encode(), user["senha_hash"].encode()):
        raise HTTPException(401, "Credenciais inválidas")
    token = criar_token(user["id"], user["email"])
    safe  = {k: v for k, v in dict(user).items() if k != "senha_hash"}
    return {"token": token, "user": safe}

@app.get("/auth/me")
def me(user=Depends(get_current_user)):
    return {k: v for k, v in user.items() if k != "senha_hash"}

# ─────────────────────────────────────────
#  GROQ KEY
# ─────────────────────────────────────────
@app.put("/config/groq")
def salvar_groq_key(body: GroqKeyBody, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn,
        "UPDATE usuarios SET groq_key = %s, usar_ia_propria = %s WHERE id = %s",
        (body.groq_key, body.usar_ia_propria, user["id"]))
    return {"ok": True}

# ─────────────────────────────────────────
#  AI CONFIG
# ─────────────────────────────────────────
@app.get("/ai-config/modelos")
def listar_modelos(user=Depends(get_current_user)):
    return {"modelos": GROQ_MODELOS_FALLBACK}

@app.get("/ai-config")
def get_ai_config(user=Depends(get_current_user), conn=Depends(get_db)):
    cfg = db_one(conn, "SELECT * FROM ai_config WHERE usuario_id = %s", (user["id"],))
    return dict(cfg) if cfg else {}

@app.post("/ai-config")
def salvar_ai_config(body: AIConfigBody, user=Depends(get_current_user), conn=Depends(get_db)):
    # Merge parcial: campos não enviados mantêm o valor já salvo (antes eram resetados ao padrão)
    b = body.dict()
    atual = db_one(conn, "SELECT * FROM ai_config WHERE usuario_id = %s", (user["id"],))
    if atual:
        atual = dict(atual)
        for k in body.dict(exclude_unset=True).keys():
            atual[k] = b[k]
        for k in list(b.keys()):
            if k not in body.dict(exclude_unset=True) and atual.get(k) is not None:
                b[k] = atual[k]
    # Garante que campos opcionais vazios virem None (NULL no banco) em vez de string vazia
    campos_texto = [
        "persona_nome", "prompt_sistema", "modelo",
        "produto_nome", "produto_descricao", "produto_preco",
        "midia_abertura_url", "midia_abertura_tipo", "midia_abertura_caption",
        "midia_fechamento_url", "midia_fechamento_tipo", "midia_fechamento_caption",
        "gatilhos_parada", "horario_inicio", "horario_fim",
    ]
    for campo in campos_texto:
        if b.get(campo) == "":
            b[campo] = None
    db_exec(conn, """
        INSERT INTO ai_config (
            usuario_id, persona_nome, prompt_sistema, temperatura, modelo,
            produto_nome, produto_descricao, produto_preco,
            midia_abertura_url, midia_abertura_tipo, midia_abertura_caption,
            midia_fechamento_url, midia_fechamento_tipo, midia_fechamento_caption,
            gatilhos_parada, horario_inicio, horario_fim,
            delay_mensagens, max_followups, intervalo_followup
        ) VALUES (
            %s,%s,%s,%s,%s,
            %s,%s,%s,
            %s,%s,%s,
            %s,%s,%s,
            %s,%s,%s,
            %s,%s,%s
        )
        ON CONFLICT (usuario_id) DO UPDATE SET
            persona_nome             = EXCLUDED.persona_nome,
            prompt_sistema           = EXCLUDED.prompt_sistema,
            temperatura              = EXCLUDED.temperatura,
            modelo                   = EXCLUDED.modelo,
            produto_nome             = EXCLUDED.produto_nome,
            produto_descricao        = EXCLUDED.produto_descricao,
            produto_preco            = EXCLUDED.produto_preco,
            midia_abertura_url       = EXCLUDED.midia_abertura_url,
            midia_abertura_tipo      = EXCLUDED.midia_abertura_tipo,
            midia_abertura_caption   = EXCLUDED.midia_abertura_caption,
            midia_fechamento_url     = EXCLUDED.midia_fechamento_url,
            midia_fechamento_tipo    = EXCLUDED.midia_fechamento_tipo,
            midia_fechamento_caption = EXCLUDED.midia_fechamento_caption,
            gatilhos_parada          = EXCLUDED.gatilhos_parada,
            horario_inicio           = EXCLUDED.horario_inicio,
            horario_fim              = EXCLUDED.horario_fim,
            delay_mensagens          = EXCLUDED.delay_mensagens,
            max_followups            = EXCLUDED.max_followups,
            intervalo_followup       = EXCLUDED.intervalo_followup,
            atualizado_em            = NOW()
    """, (
        user["id"],
        b["persona_nome"], b["prompt_sistema"], b["temperatura"], b["modelo"],
        b["produto_nome"], b["produto_descricao"], b["produto_preco"],
        b["midia_abertura_url"], b["midia_abertura_tipo"], b["midia_abertura_caption"],
        b["midia_fechamento_url"], b["midia_fechamento_tipo"], b["midia_fechamento_caption"],
        b["gatilhos_parada"], b["horario_inicio"], b["horario_fim"],
        b["delay_mensagens"], b["max_followups"], b["intervalo_followup"],
    ))
    return {"ok": True}

# ─────────────────────────────────────────
#  CONTACTS
# ─────────────────────────────────────────
@app.get("/contacts")
def listar_contacts(status: Optional[str] = None, user=Depends(get_current_user), conn=Depends(get_db)):
    if status:
        rows = db_all(conn,
            "SELECT * FROM contacts WHERE usuario_id = %s AND status = %s ORDER BY criado_em DESC",
            (user["id"], status))
    else:
        rows = db_all(conn,
            "SELECT * FROM contacts WHERE usuario_id = %s ORDER BY criado_em DESC",
            (user["id"],))
    return [dict(r) for r in rows]

@app.post("/contacts")
def criar_contact(body: ContactBody, user=Depends(get_current_user), conn=Depends(get_db)):
    row = db_exec(conn,
        "INSERT INTO contacts (usuario_id, nome, telefone, empresa, cargo, notas) VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
        (user["id"], body.nome, body.telefone, body.empresa, body.cargo, body.notas))
    return dict(row)

@app.put("/contacts/{contact_id}")
def atualizar_contact(contact_id: int, body: ContactBody, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn,
        "UPDATE contacts SET nome=%s, telefone=%s, empresa=%s, cargo=%s, notas=%s, atualizado_em=NOW() WHERE id=%s AND usuario_id=%s",
        (body.nome, body.telefone, body.empresa, body.cargo, body.notas, contact_id, user["id"]))
    return {"ok": True}

@app.patch("/contacts/{contact_id}/status")
def atualizar_status_contact(contact_id: int, body: ContactStatusBody, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn,
        "UPDATE contacts SET status=%s, atualizado_em=NOW() WHERE id=%s AND usuario_id=%s",
        (body.status, contact_id, user["id"]))
    return {"ok": True}

@app.delete("/contacts/{contact_id}")
def deletar_contact(contact_id: int, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn, "DELETE FROM contacts WHERE id=%s AND usuario_id=%s", (contact_id, user["id"]))
    return {"ok": True}

@app.post("/contacts/import-csv")
async def importar_csv(file: UploadFile = File(...), user=Depends(get_current_user), conn=Depends(get_db)):
    content  = await file.read()
    reader   = csv.DictReader(io.StringIO(content.decode("utf-8")))
    inseridos = 0
    erros     = []
    for i, row in enumerate(reader):
        try:
            telefone = row.get("telefone") or row.get("phone") or row.get("numero")
            nome     = row.get("nome")     or row.get("name")  or "Sem nome"
            if not telefone:
                erros.append(f"Linha {i+2}: telefone ausente")
                continue
            db_exec(conn,
                "INSERT INTO contacts (usuario_id, nome, telefone, empresa, cargo) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (user["id"], nome, telefone,
                 row.get("empresa") or row.get("company"),
                 row.get("cargo")   or row.get("role")))
            inseridos += 1
        except Exception as e:
            erros.append(f"Linha {i+2}: {str(e)}")
    return {"inseridos": inseridos, "erros": erros}

# ─────────────────────────────────────────
#  CAMPAIGNS
# ─────────────────────────────────────────
@app.get("/campaigns")
def listar_campaigns(user=Depends(get_current_user), conn=Depends(get_db)):
    rows = db_all(conn, "SELECT * FROM campaigns WHERE usuario_id=%s ORDER BY criado_em DESC", (user["id"],))
    return [dict(r) for r in rows]

@app.post("/campaigns")
def criar_campaign(body: CampaignBody, user=Depends(get_current_user), conn=Depends(get_db)):
    camp = db_exec(conn,
        "INSERT INTO campaigns (usuario_id, nome, velocidade, total_contatos, status) VALUES (%s,%s,%s,%s,'rascunho') RETURNING *",
        (user["id"], body.nome, body.velocidade, len(body.contact_ids)))
    for cid in body.contact_ids:
        try:
            db_exec(conn,
                "INSERT INTO campaign_contacts (campaign_id, contact_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                (camp["id"], cid))
        except: pass
    return dict(camp)

@app.patch("/campaigns/{campaign_id}/status")
async def atualizar_status_campaign(campaign_id: int, body: ContactStatusBody, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn,
        "UPDATE campaigns SET status=%s, atualizado_em=NOW() WHERE id=%s AND usuario_id=%s",
        (body.status, campaign_id, user["id"]))
    if body.status == "ativa":
        camp = db_one(conn, "SELECT * FROM campaigns WHERE id=%s AND usuario_id=%s", (campaign_id, user["id"]))
        if camp:
            await enfileirar_campanha(campaign_id, user["id"], camp["velocidade"], conn)
    return {"ok": True}

@app.delete("/campaigns/{campaign_id}")
def deletar_campaign(campaign_id: int, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn, "DELETE FROM campaigns WHERE id=%s AND usuario_id=%s", (campaign_id, user["id"]))
    return {"ok": True}

# ─────────────────────────────────────────
#  CONVERSATIONS
# ─────────────────────────────────────────
@app.get("/conversations")
def listar_conversations(user=Depends(get_current_user), conn=Depends(get_db)):
    rows = db_all(conn, """
        SELECT c.*, ct.nome as contact_nome, ct.telefone as contact_telefone
        FROM conversations c
        LEFT JOIN contacts ct ON ct.id = c.contact_id
        WHERE c.usuario_id = %s
        ORDER BY c.atualizado_em DESC
    """, (user["id"],))
    return [dict(r) for r in rows]

@app.get("/conversations/{conv_id}/messages")
def messages_da_conversa(conv_id: int, user=Depends(get_current_user), conn=Depends(get_db)):
    conv = db_one(conn, "SELECT id FROM conversations WHERE id=%s AND usuario_id=%s", (conv_id, user["id"]))
    if not conv:
        raise HTTPException(404, "Conversa não encontrada")
    rows = db_all(conn, "SELECT * FROM messages WHERE conversation_id=%s ORDER BY timestamp ASC", (conv_id,))
    return [dict(r) for r in rows]

@app.patch("/conversations/{conv_id}/modo")
def alterar_modo_conversa(conv_id: int, body: ConversationModoBody, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn,
        "UPDATE conversations SET modo=%s, atualizado_em=NOW() WHERE id=%s AND usuario_id=%s",
        (body.modo, conv_id, user["id"]))
    return {"ok": True}

@app.post("/conversations/send")
async def enviar_mensagem_manual(body: SendMessageBody, user=Depends(get_current_user), conn=Depends(get_db)):
    conv = db_one(conn, "SELECT * FROM conversations WHERE id=%s AND usuario_id=%s", (body.conversation_id, user["id"]))
    if not conv:
        raise HTTPException(404, "Conversa não encontrada")
    db_exec(conn,
        "INSERT INTO messages (conversation_id, role, content, midia_url, midia_tipo) VALUES (%s,'assistant',%s,%s,%s)",
        (body.conversation_id, body.content, body.midia_url, body.midia_tipo))
    async with httpx.AsyncClient() as client:
        await client.post(f"{BAILEYS_URL}/ia-responder", json={
            "number":  conv["jid"].replace("@s.whatsapp.net", "").replace("@lid", ""),
            "message": body.content
        })
    return {"ok": True}

# ─────────────────────────────────────────
#  WHATSAPP STATUS
# ─────────────────────────────────────────
@app.get("/whatsapp/status")
def wpp_status(user=Depends(get_current_user)):
    try:
        r = httpx.get(f"{BAILEYS_URL}/status", timeout=15)
        return r.json()
    except:
        return {"connected": False, "number": ""}

@app.post("/whatsapp/logout")
async def wpp_logout(user=Depends(get_current_user)):
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(f"{BAILEYS_URL}/logout")
            return r.json()
    except Exception as e:
        raise HTTPException(502, f"Baileys indisponível: {e}")

@app.get("/whatsapp/qrcode")
async def wpp_qrcode(user=Depends(get_current_user)):
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r    = await client.get(f"{BAILEYS_URL}/qrcode")
            html = r.text
            match = re.search(r'src="(data:image[^"]+)"', html)
            if match:
                return {"qr": match.group(1)}
            return {"qr": None}
    except:
        return {"qr": None}

@app.get("/whatsapp/qrcode-json")
async def wpp_qrcode_json(user=Depends(get_current_user)):
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{BAILEYS_URL}/qrcode-json")
            return r.json()
    except:
        return {"qr": None}

# ─────────────────────────────────────────
#  ANALYTICS
# ─────────────────────────────────────────
@app.get("/analytics")
def analytics(user=Depends(get_current_user), conn=Depends(get_db)):
    totais = db_one(conn, """
        SELECT
            COUNT(DISTINCT c.id)                                           AS total_contatos,
            COUNT(DISTINCT CASE WHEN c.status != 'pendente' THEN c.id END) AS abordados,
            COUNT(DISTINCT CASE WHEN c.status = 'qualificado' THEN c.id END) AS qualificados,
            COUNT(DISTINCT CASE WHEN c.status = 'convertido'  THEN c.id END) AS convertidos
        FROM contacts c WHERE c.usuario_id = %s
    """, (user["id"],))
    historico = db_all(conn, """
        SELECT data, abordados, responderam, qualificados, convertidos, msgs_enviadas, msgs_recebidas
        FROM analytics_daily WHERE usuario_id = %s ORDER BY data DESC LIMIT 30
    """, (user["id"],))
    return {
        "totais":    dict(totais),
        "historico": [dict(r) for r in historico]
    }

# ─────────────────────────────────────────
#  WEBHOOK — recebe eventos do Baileys
# ─────────────────────────────────────────
@app.post("/webhook/mensagem")
async def webhook_mensagem(payload: dict, conn=Depends(get_db), x_salesforce_token: str = Header(default="")):
    # Marca se a chamada veio do Baileys (chave compartilhada). Sempre sobrescrito: o corpo não é confiável.
    try:
        import salesforce as _salesforce
        payload["_sf_autenticado"] = _salesforce.token_valido(x_salesforce_token)
    except Exception:
        payload["_sf_autenticado"] = False
    await processar_mensagem(payload, conn)
    return {"ok": True}

# ─────────────────────────────────────────
#  TRANSCRIÇÃO DE ÁUDIO (Groq Whisper)
#  Endpoint NOVO e isolado: não altera nenhum fluxo existente.
#  Chamado pelo Baileys quando chega um áudio; devolve só o texto.
# ─────────────────────────────────────────
GROQ_AUDIO_URL    = "https://api.groq.com/openai/v1/audio/transcriptions"
# large-v3 = mais preciso (padrão); turbo = mais rápido, serve de reserva.
# Dá para forçar outro com a variável GROQ_AUDIO_MODELO.
GROQ_AUDIO_MODELOS = [m for m in [os.getenv("GROQ_AUDIO_MODELO", "").strip(), "whisper-large-v3", "whisper-large-v3-turbo"] if m]
GROQ_AUDIO_MODELOS = list(dict.fromkeys(GROQ_AUDIO_MODELOS))
# Dica de contexto: ajuda o Whisper com fala informal, gíria e pt-BR. Pode trocar via AUDIO_PROMPT.
AUDIO_PROMPT = os.getenv("AUDIO_PROMPT", "Conversa informal de WhatsApp em português do Brasil, com gírias e fala rápida: mano, cara, beleza, né, tá, testando.")
AUDIO_MAX_BYTES   = 24 * 1024 * 1024   # limite da Groq é 25 MB

# Gemini (opcional): se GEMINI_API_KEY existir, ele transcreve primeiro (mais fiel em fala informal)
# e o Whisper da Groq vira reserva. Sem GEMINI_API_KEY, tudo continua só com a Groq.
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODELOS = list(dict.fromkeys([m for m in [os.getenv("GEMINI_MODEL", "").strip(), "gemini-3.5-flash-lite", "gemini-3-flash-preview"] if m]))
GEMINI_PROMPT = os.getenv("GEMINI_AUDIO_PROMPT", (
    "Transcreva fielmente este áudio de WhatsApp, em português do Brasil. "
    "Escreva exatamente o que a pessoa disse, mantendo gírias e o jeito de falar, com pontuação natural. "
    "Responda SOMENTE com a transcrição, sem comentários, sem aspas e sem explicar nada. "
    "Se não houver fala compreensível, responda exatamente: [SEM_FALA]"))

async def _transcrever_gemini(client, dados: bytes, mime: str):
    """Retorna o texto ('' se sem fala) ou None se falhou (aí cai para a Groq)."""
    import base64
    mime = (mime or "audio/ogg").split(";")[0].strip() or "audio/ogg"
    corpo = {
        "contents": [{"parts": [
            {"text": GEMINI_PROMPT},
            {"inlineData": {"mimeType": mime, "data": base64.b64encode(dados).decode()}},
        ]}],
        "generationConfig": {"temperature": 0},
    }
    for modelo in GEMINI_MODELOS:
        try:
            resp = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
                headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                json=corpo,
            )
            if resp.status_code != 200:
                print(f"🔴 [audio] Gemini {modelo} -> {resp.status_code}: {resp.text[:200]}")
                continue
            partes = (((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
            texto = "".join(p.get("text", "") for p in partes if not p.get("thought")).strip()
            if texto.upper().startswith("[SEM_FALA]"):
                texto = ""
            print(f"🎙️ [audio] Transcrito com Gemini {modelo}: {len(texto)} caracteres")
            return texto
        except Exception as e:
            print(f"🔴 [audio] erro Gemini {modelo}: {e}")
    return None

@app.post("/webhook/audio")
async def webhook_audio(usuario_id: int, file: UploadFile = File(...), conn=Depends(get_db)):
    usuario = db_one(conn, "SELECT * FROM usuarios WHERE id = %s", (usuario_id,))
    if not usuario:
        return {"ok": False, "erro": "usuario_nao_encontrado", "texto": ""}

    groq_key = get_groq_key(dict(usuario))
    if not groq_key and not GEMINI_API_KEY:
        print("🔴 [audio] Sem GROQ_API_KEY nem GEMINI_API_KEY configuradas")
        return {"ok": False, "erro": "sem_chave", "texto": ""}

    dados = await file.read()
    if not dados:
        return {"ok": False, "erro": "audio_vazio", "texto": ""}
    if len(dados) > AUDIO_MAX_BYTES:
        print(f"⏭️  [audio] Muito grande ({len(dados)} bytes), ignorado")
        return {"ok": False, "erro": "audio_muito_grande", "texto": ""}

    nome = file.filename or "audio.ogg"
    mime = file.content_type or "audio/ogg"
    ultimo_erro = ""

    async with httpx.AsyncClient(timeout=90) as client:
        # 1) Gemini (se configurado)
        if GEMINI_API_KEY:
            texto = await _transcrever_gemini(client, dados, mime)
            if texto is not None:
                return {"ok": True, "texto": texto, "modelo": "gemini"}

        # 2) Whisper (Groq): principal sem Gemini, reserva com Gemini
        if groq_key:
            headers = {"Authorization": f"Bearer {groq_key}"}
            for modelo in GROQ_AUDIO_MODELOS:
                try:
                    resp = await client.post(
                        GROQ_AUDIO_URL, headers=headers,
                        data={"model": modelo, "language": "pt", "temperature": "0", "response_format": "json", "prompt": AUDIO_PROMPT},
                        files={"file": (nome, dados, mime)},
                    )
                    if resp.status_code == 200:
                        texto = (resp.json().get("text") or "").strip()
                        print(f"🎙️ [audio] Transcrito com {modelo}: {len(texto)} caracteres")
                        return {"ok": True, "texto": texto, "modelo": modelo}
                    ultimo_erro = f"{resp.status_code}: {resp.text[:200]}"
                    print(f"🔴 [audio] {modelo} falhou -> {ultimo_erro}")
                except Exception as e:
                    ultimo_erro = str(e)
                    print(f"🔴 [audio] erro {modelo}: {e}")

    return {"ok": False, "erro": ultimo_erro or "falha_na_transcricao", "texto": ""}

# ─────────────────────────────────────────
#  ROOT
# ─────────────────────────────────────────
@app.get("/")
def root():
    return {"status": "Prospector IA rodando"}

# ─────────────────────────────────────────
#  ADMIN — gerenciamento de usuários
# ─────────────────────────────────────────
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "admin-token-troque-em-producao")

def check_admin(x_admin_token: str = ""):
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(status_code=403, detail="Acesso negado")

class AdminCreateUserBody(BaseModel):
    nome: str
    email: str
    senha: str
    plano_nome: Optional[str] = "Free"

class AdminAtivoBody(BaseModel):
    ativo: bool

class AdminPlanoBody(BaseModel):
    plano_nome: str

@app.get("/admin/usuarios")
def admin_listar_usuarios(x_admin_token: str = "", conn=Depends(get_db)):
    check_admin(x_admin_token)
    # Verifica se a tabela planos existe antes de fazer o JOIN.
    # Se não existir, retorna plano_nome como NULL em vez de dar 500.
    # ── Migration necessária (rode uma vez no banco) ──────────────────────
    # CREATE TABLE IF NOT EXISTS planos (
    #     id   SERIAL PRIMARY KEY,
    #     nome TEXT NOT NULL UNIQUE
    # );
    # INSERT INTO planos (nome) VALUES ('Free'),('Pro'),('Enterprise')
    #     ON CONFLICT (nome) DO NOTHING;
    # ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS plano_id INTEGER REFERENCES planos(id);
    # ─────────────────────────────────────────────────────────────────────
    tabela_planos_existe = db_one(conn,
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'planos'"
    )
    if tabela_planos_existe:
        rows = db_all(conn, """
            SELECT u.id, u.nome, u.email, u.ativo, u.created_at as criado_em,
                   COALESCE(p.nome, 'Free') as plano_nome
            FROM usuarios u
            LEFT JOIN planos p ON p.id = u.plano_id
            ORDER BY u.created_at DESC
        """)
    else:
        rows = db_all(conn, """
            SELECT id, nome, email, ativo, created_at as criado_em,
                   'Free' as plano_nome
            FROM usuarios
            ORDER BY created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/admin/usuarios")
def admin_criar_usuario(body: AdminCreateUserBody, x_admin_token: str = "", conn=Depends(get_db)):
    check_admin(x_admin_token)
    existe = db_one(conn, "SELECT id FROM usuarios WHERE email = %s", (body.email,))
    if existe:
        raise HTTPException(400, "Email já cadastrado")
    plano = db_one(conn, "SELECT id FROM planos WHERE nome = %s LIMIT 1", (body.plano_nome,))
    senha_hash = bcrypt.hashpw(body.senha.encode(), bcrypt.gensalt()).decode()
    user = db_exec(conn,
        "INSERT INTO usuarios (nome, email, senha_hash, plano_id, ativo) VALUES (%s,%s,%s,%s,TRUE) RETURNING id, nome, email",
        (body.nome, body.email, senha_hash, plano["id"] if plano else None))
    return dict(user)

@app.patch("/admin/usuarios/{user_id}/ativo")
def admin_toggle_ativo(user_id: int, body: AdminAtivoBody, x_admin_token: str = "", conn=Depends(get_db)):
    check_admin(x_admin_token)
    db_exec(conn, "UPDATE usuarios SET ativo=%s WHERE id=%s", (body.ativo, user_id))
    return {"ok": True}

@app.patch("/admin/usuarios/{user_id}/plano")
def admin_trocar_plano(user_id: int, body: AdminPlanoBody, x_admin_token: str = "", conn=Depends(get_db)):
    check_admin(x_admin_token)
    plano = db_one(conn, "SELECT id FROM planos WHERE nome = %s LIMIT 1", (body.plano_nome,))
    if not plano:
        raise HTTPException(404, "Plano não encontrado")
    db_exec(conn, "UPDATE usuarios SET plano_id=%s WHERE id=%s", (plano["id"], user_id))
    return {"ok": True}

@app.delete("/admin/usuarios/{user_id}")
def admin_deletar_usuario(user_id: int, x_admin_token: str = "", conn=Depends(get_db)):
    check_admin(x_admin_token)
    db_exec(conn, "DELETE FROM usuarios WHERE id=%s", (user_id,))
    return {"ok": True}

@app.get("/admin/planos")
def admin_listar_planos(x_admin_token: str = "", conn=Depends(get_db)):
    check_admin(x_admin_token)
    rows = db_all(conn, "SELECT * FROM planos ORDER BY id")
    return [dict(r) for r in rows]

# ═══════════════════════════════════════════════════════════════════
#  SPEEDIO — MÓDULOS NOVOS
#  Tudo abaixo é adição pura. Zero mudança no código acima.
# ═══════════════════════════════════════════════════════════════════

import time as time_module

SERPER_API_KEY = os.getenv("SERPER_API_KEY", "")
RECEITAWS_URL  = "https://www.receitaws.com.br/v1/cnpj"

# ─────────────────────────────────────────
#  SCHEMAS — LEADS
# ─────────────────────────────────────────
class LeadSearchBody(BaseModel):
    nicho:  str
    cidade: str
    bairro: Optional[str] = None

class LeadStatusBody(BaseModel):
    status: str

class ChatbotQueryBody(BaseModel):
    pergunta: str

class ServiceItemBody(BaseModel):
    nome: str
    descricao: Optional[str] = ""
    palavras_chave: Optional[str] = ""
    ativo: Optional[bool] = True

class AISettingsBody(BaseModel):
    limite_tokens_diario: int = 100000
    modelo_economico: str = "openai/gpt-oss-20b"
    modelo_avancado: str = "openai/gpt-oss-120b"

class DiscoveryRuleBody(BaseModel):
    nome: str
    nicho: str
    cidade: str
    bairro: Optional[str] = None
    intervalo_horas: Optional[int] = 24
    ativo: Optional[bool] = False

class DiscoveryRuleStatusBody(BaseModel):
    ativo: bool

# ─────────────────────────────────────────
#  HELPERS — SERPER / MAPS
# ─────────────────────────────────────────
def limpar_telefone(raw) -> str:
    if not raw: return ""
    if isinstance(raw, dict):
        raw = raw.get("number") or raw.get("value") or str(raw)
    nums = re.sub(r"\D", "", str(raw))
    if nums.startswith("55") and len(nums) >= 12:
        nums = nums[2:]
    if len(nums) == 11: return f"({nums[:2]}) {nums[2:7]}-{nums[7:]}"
    if len(nums) == 10: return f"({nums[:2]}) {nums[2:6]}-{nums[6:]}"
    return nums

def extrair_coordenadas(lugar: dict) -> tuple:
    lat = lugar.get("latitude") or lugar.get("lat") or ""
    lng = lugar.get("longitude") or lugar.get("lng") or ""
    if lat and lng: return lat, lng
    for campo in ("coordinates", "position", "location"):
        sub = lugar.get(campo)
        if isinstance(sub, dict):
            lat = sub.get("lat") or sub.get("latitude") or ""
            lng = sub.get("lng") or sub.get("longitude") or ""
            if lat and lng: return lat, lng
    return "", ""

def buscar_place_details(place_id: str) -> dict:
    """Busca telefone e website via Serper Places Details."""
    if not place_id:
        return {}
    try:
        r = httpx.post(
            "https://google.serper.dev/maps",
            headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
            json={"q": f"place_id:{place_id}", "gl": "br", "hl": "pt-br"},
            timeout=10,
        )
        if r.status_code == 200:
            places = r.json().get("places", [])
            if places:
                return places[0]
    except:
        pass
    return {}

def buscar_maps(query: str) -> list:
    try:
        r = httpx.post(
            "https://google.serper.dev/places",
            headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
            json={"q": query, "gl": "br", "hl": "pt-br"},
            timeout=15,
        )
        lugares = r.json().get("places", []) if r.status_code == 200 else []
        # Para cada lugar sem telefone, tenta buscar detalhes pelo place_id
        for lugar in lugares:
            if not lugar.get("phoneNumber") and not lugar.get("phone"):
                place_id = lugar.get("placeId") or lugar.get("place_id") or ""
                if place_id:
                    detalhes = buscar_place_details(place_id)
                    if detalhes.get("phoneNumber"):
                        lugar["phoneNumber"] = detalhes["phoneNumber"]
                    if not lugar.get("website") and detalhes.get("website"):
                        lugar["website"] = detalhes["website"]
        return lugares
    except:
        return []

def buscar_linkedin(empresa: str, cidade: str) -> str:
    """Busca URL do LinkedIn da empresa via Serper web search."""
    try:
        r = httpx.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
            json={"q": f"{empresa} {cidade} site:linkedin.com/company", "gl": "br"},
            timeout=10,
        )
        if r.status_code == 200:
            results = r.json().get("organic", [])
            for item in results:
                link = item.get("link", "")
                if "linkedin.com/company" in link:
                    return link
    except:
        pass
    return ""

# ─────────────────────────────────────────
#  HELPERS — RECEITAWS
# ─────────────────────────────────────────
def buscar_cnpj(cnpj: str) -> dict:
    """Busca dados da empresa na ReceitaWS. Gratuita, sem autenticação."""
    cnpj_limpo = re.sub(r"\D", "", cnpj)
    if len(cnpj_limpo) != 14:
        return {}
    try:
        r = httpx.get(f"{RECEITAWS_URL}/{cnpj_limpo}", timeout=15)
        if r.status_code == 200:
            return r.json()
    except:
        pass
    return {}

def extrair_cnpj_do_texto(texto: str) -> str:
    """Tenta extrair CNPJ de um texto (endereço, website, etc)."""
    match = re.search(r"\d{2}[\.\-]?\d{3}[\.\-]?\d{3}[\/]?\d{4}[\-]?\d{2}", texto)
    return match.group(0) if match else ""

# ─────────────────────────────────────────
#  HELPERS — SCORE COMERCIAL HEURÍSTICO
# ─────────────────────────────────────────
# ─────────────────────────────────────────
#  WORKER — ENRICHER (consome fila Redis)
# ─────────────────────────────────────────
async def processar_enrichment(lead_id: int):
    """
    Cloud Function simulada — container independente consome essa fila.
    1. Busca lead no banco
    2. ReceitaWS → CNPJ, porte, sócios
    3. Serper → LinkedIn
    4. Calcula score comercial heurístico sem IA
    5. Salva tudo no banco
    """
    conn = get_conn_raw()
    try:
        lead = db_one(conn, "SELECT * FROM leads WHERE id = %s", (lead_id,))
        if not lead:
            print(f"⚠️ Lead {lead_id} não encontrado")
            return
        lead = dict(lead)

        print(f"🔍 Enriquecendo lead {lead_id}: {lead.get('nome')}")

        dados_receita = {}
        cnpj = lead.get("cnpj") or ""

        # ── Tenta achar CNPJ pelo website se não tiver ──────────────
        if not cnpj and lead.get("website"):
            cnpj = extrair_cnpj_do_texto(lead.get("website", ""))

        # ── ReceitaWS ────────────────────────────────────────────────
        if cnpj:
            print(f"📋 Buscando CNPJ {cnpj}...")
            dados_receita = buscar_cnpj(cnpj)
            time_module.sleep(1)  # respeita rate limit da ReceitaWS

        porte             = dados_receita.get("porte", "") or ""
        socios            = dados_receita.get("qsa", []) or []
        situacao          = dados_receita.get("situacao", "") or ""
        cnpj_confirmado   = dados_receita.get("cnpj", cnpj) or cnpj

        # ── LinkedIn via Serper ──────────────────────────────────────
        print(f"🔗 Buscando LinkedIn...")
        linkedin_url = buscar_linkedin(lead.get("nome", ""), lead.get("cidade", ""))

        # Score comercial heurístico, sem chamada de IA/token nesta etapa.
        lead_scoring = {**lead, "porte": porte, "situacao_cadastral": situacao}
        score_value, _digital_unused, score_reasons, *_ = calcular_scores(lead_scoring, {"site_verificado": False, "tecnico": {}})
        score_data = {"score_ia": score_value, "score_justificativa": "Pontuação comercial heurística baseada nos dados disponíveis: " + "; ".join(score_reasons), "mensagem_wpp": ""}

        # ── Salva tudo no banco ──────────────────────────────────────
        db_exec(conn, """
            UPDATE leads SET
                cnpj               = %s,
                porte              = %s,
                socios             = %s,
                situacao_cadastral = %s,
                linkedin_url       = %s,
                score_comercial    = %s,
                score_ia           = %s,
                score_justificativa= %s,
                mensagem_wpp       = %s,
                status             = 'enriquecido',
                enriched_at        = NOW(),
                updated_at         = NOW()
            WHERE id = %s
        """, (
            cnpj_confirmado,
            porte,
            json.dumps(socios),
            situacao,
            linkedin_url,
            score_data["score_ia"],
            score_data["score_ia"],
            score_data["score_justificativa"],
            score_data["mensagem_wpp"],
            lead_id,
        ))

        print(f"✅ Lead {lead_id} enriquecido! Score: {score_data['score_ia']}")

    except Exception as e:
        print(f"🔴 Erro ao enriquecer lead {lead_id}: {e}")
        db_exec(conn, "UPDATE leads SET status='erro_enrichment' WHERE id=%s", (lead_id,))
    finally:
        conn.close()


async def worker_enricher():
    """Worker que consome a fila fila_enricher do Redis."""
    redis = await aioredis.from_url(REDIS_URL)
    print("🔄 Worker enricher iniciado")
    while True:
        try:
            job = await redis.blpop("fila_enricher", timeout=15)
            if not job:
                continue
            data    = json.loads(job[1])
            lead_id = data["lead_id"]
            print(f"📥 Processando enrichment lead_id={lead_id}")
            await processar_enrichment(lead_id)
        except Exception as e:
            print(f"Erro no worker enricher: {e}")
            await asyncio.sleep(5)

# ─────────────────────────────────────────
#  LIFESPAN — adiciona worker_enricher
# ─────────────────────────────────────────
# ATENÇÃO: substitui o lifespan original para incluir o novo worker.
# O lifespan original está definido acima — este sobrescreve.
@asynccontextmanager
async def lifespan_speedio(app: FastAPI):
    task_camp    = asyncio.create_task(worker_campanhas())
    task_fu      = asyncio.create_task(worker_followups())
    task_enricher= asyncio.create_task(worker_enricher())
    task_discovery = asyncio.create_task(worker_discovery())
    yield
    task_camp.cancel()
    task_fu.cancel()
    task_enricher.cancel()
    task_discovery.cancel()

# Reaplica o lifespan com o novo worker
app.router.lifespan_context = lifespan_speedio

# ─────────────────────────────────────────
#  ROUTES — LEADS
# ─────────────────────────────────────────

def geocodificar_coords(lat: str, lng: str) -> dict:
    try:
        resp = httpx.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": lat, "lon": lng, "format": "json", "addressdetails": 1},
            headers={"User-Agent": "speedio-app/1.0"},
            timeout=8,
        )
        if resp.status_code == 200:
            data = resp.json()
            addr = data.get("address", {})
            rua    = addr.get("road") or addr.get("pedestrian") or addr.get("street") or ""
            numero = addr.get("house_number", "")
            end_fmt = f"{rua}, {numero}".strip(", ") if rua else ""
            bairro  = (addr.get("suburb") or addr.get("neighbourhood") or
                       addr.get("quarter") or addr.get("district") or
                       addr.get("city_district") or "")
            cidade  = addr.get("city") or addr.get("town") or addr.get("municipality") or ""
            return {"endereco": end_fmt, "bairro": bairro, "cidade": cidade}
    except:
        pass
    return {}

def extrair_bairro_e_cidade(endereco: str) -> tuple:
    if not endereco: return "", ""
    limpo = re.sub(r",?\s*\d{5}-\d{3}", "", endereco)
    limpo = re.sub(r",?\s*Brasil\s*$", "", limpo, flags=re.IGNORECASE).strip()
    partes = [p.strip() for p in limpo.split(",")]
    bairro, cidade = "", ""
    if len(partes) >= 2:
        ultima = partes[-1]
        cidade = re.split(r"\s*-\s*[A-Z]{2}$", ultima)[0].strip()
        primeira = partes[0]
        if " - " in primeira:
            bairro = primeira.split(" - ", 1)[-1].strip()
        elif len(partes) >= 3:
            bairro = partes[-2].strip()
    return bairro, cidade

@app.post("/leads/search")
async def buscar_leads(body: LeadSearchBody, user=Depends(get_current_user), conn=Depends(get_db)):
    bairros = [b.strip() for b in (body.bairro or "").split(",") if b.strip()]
    queries = []
    if bairros:
        for b in bairros:
            queries.append(f"{body.nicho} em {b} {body.cidade}")
    else:
        queries.append(f"{body.nicho} em {body.cidade}")
        queries.append(f"{body.nicho} {body.cidade} centro")

    vistos, inseridos, duplicatas = set(), 0, 0

    for query in queries:
        lugares = buscar_maps(query)
        for lugar in lugares:
            nome = lugar.get("title", "").strip()
            if not nome: continue

            place_id = lugar.get("placeId") or lugar.get("place_id") or ""
            chave = place_id or nome
            if chave in vistos: continue
            vistos.add(chave)

            telefone = limpar_telefone(lugar.get("phoneNumber") or lugar.get("phone") or "")
            website  = lugar.get("website", "") or lugar.get("siteUrl", "")
            maps_url = f"https://www.google.com/maps/place/?q=place_id:{place_id}" if place_id else lugar.get("link", "")
            rating   = str(lugar.get("rating", ""))
            lat, lng = extrair_coordenadas(lugar)

            endereco     = lugar.get("address", "")
            bairro_final = ""
            cidade_final = body.cidade

            if lat and lng:
                geo = geocodificar_coords(str(lat), str(lng))
                if geo.get("endereco"): endereco     = geo["endereco"]
                if geo.get("bairro"):   bairro_final = geo["bairro"]
                if geo.get("cidade"):   cidade_final = geo["cidade"]
            else:
                bairro_final, cidade_ext = extrair_bairro_e_cidade(endereco)
                if cidade_ext: cidade_final = cidade_ext

            try:
                cur = conn.cursor()
                cur.execute(adapt_sql("""
                    INSERT INTO leads (nome, telefone, whatsapp, endereco, bairro, cidade, nicho, place_id, maps_url, website, rating, lat, lng)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (place_id) DO UPDATE SET
                        telefone   = CASE WHEN leads.telefone IS NULL OR leads.telefone = '' THEN EXCLUDED.telefone ELSE leads.telefone END,
                        whatsapp   = CASE WHEN leads.whatsapp IS NULL OR leads.whatsapp = '' THEN EXCLUDED.whatsapp ELSE leads.whatsapp END,
                        website    = CASE WHEN leads.website  IS NULL OR leads.website  = '' THEN EXCLUDED.website  ELSE leads.website  END,
                        updated_at = NOW()
                    RETURNING id
                """), (nome, telefone, telefone, endereco, bairro_final, cidade_final, body.nicho,
                      place_id or nome, maps_url, website, rating, str(lat), str(lng)))
                row = cur.fetchone()
                conn.commit()
                if row:
                    inseridos += 1
                else:
                    duplicatas += 1
            except Exception:
                duplicatas += 1

            import time as _t; _t.sleep(0.4)

    return {"encontrados": inseridos, "duplicatas": duplicatas, "total_queries": len(queries)}


async def worker_discovery():
    """Executa buscas programadas apenas para regras explicitamente ativadas. Não chama IA nem envia mensagens."""
    print("🧭 Worker de descoberta programada iniciado")
    while True:
        conn=get_conn_raw()
        try:
            rules=db_all(conn,"""SELECT * FROM discovery_rules WHERE ativo=1
                AND (ultima_execucao IS NULL OR datetime(ultima_execucao) <= datetime('now', '-' || intervalo_horas || ' hours'))
                ORDER BY COALESCE(ultima_execucao,'1970-01-01') ASC LIMIT 3""")
            for rule_row in rules:
                rule=dict(rule_row)
                # Marca antes de executar para evitar repetição imediata em caso de erro/restart.
                db_exec(conn,"UPDATE discovery_rules SET ultima_execucao=CURRENT_TIMESTAMP WHERE id=%s",(rule["id"],))
                try:
                    await buscar_leads(LeadSearchBody(nicho=rule["nicho"],cidade=rule["cidade"],bairro=rule.get("bairro") or ""),{"id":rule["usuario_id"]},conn)
                    print(f"🧭 Regra automática concluída: {rule['nome']}")
                except Exception as exc:
                    print(f"⚠️ Regra automática {rule['id']} falhou: {exc}")
        except Exception as exc:
            print(f"⚠️ Worker de descoberta: {exc}")
        finally:
            conn.close()
        await asyncio.sleep(900)

@app.get("/leads")
def listar_leads(
    cidade: Optional[str] = None,
    nicho:  Optional[str] = None,
    status: Optional[str] = None,
    user=Depends(get_current_user),
    conn=Depends(get_db)
):
    filtros = []
    params  = []
    if cidade: filtros.append("cidade ILIKE %s"); params.append(f"%{cidade}%")
    if nicho:  filtros.append("nicho  ILIKE %s"); params.append(f"%{nicho}%")
    if status: filtros.append("status = %s");     params.append(status)

    where = ("WHERE " + " AND ".join(filtros)) if filtros else ""
    rows  = db_all(conn, f"SELECT * FROM leads {where} ORDER BY score_ia DESC NULLS LAST, created_at DESC", params)
    return [dict(r) for r in rows]


@app.get("/leads/{lead_id}")
def get_lead(lead_id: int, user=Depends(get_current_user), conn=Depends(get_db)):
    lead = db_one(conn, "SELECT * FROM leads WHERE id = %s", (lead_id,))
    if not lead:
        raise HTTPException(404, "Lead não encontrado")
    return dict(lead)


@app.patch("/leads/{lead_id}/status")
def atualizar_status_lead(lead_id: int, body: LeadStatusBody, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn, "UPDATE leads SET status=%s, updated_at=NOW() WHERE id=%s", (body.status, lead_id))
    return {"ok": True}


@app.delete("/leads/{lead_id}")
def deletar_lead(lead_id: int, user=Depends(get_current_user), conn=Depends(get_db)):
    db_exec(conn, "DELETE FROM leads WHERE id=%s", (lead_id,))
    return {"ok": True}


# ─────────────────────────────────────────
#  ROUTES — ENRICHER (direto, sem Redis)
# ─────────────────────────────────────────

async def _processar_lead(lead_id: int, conn):
    import time as _t
    lead = db_one(conn, "SELECT * FROM leads WHERE id=%s", (lead_id,))
    if not lead:
        return
    lead = dict(lead)

    # ReceitaWS
    cnpj = lead.get("cnpj") or ""
    dados_receita = {}
    if cnpj:
        dados_receita = buscar_cnpj(cnpj)
        _t.sleep(1)

    porte    = dados_receita.get("porte", "") or ""
    socios   = dados_receita.get("qsa", []) or []
    situacao = dados_receita.get("situacao", "") or ""
    cnpj_ok  = dados_receita.get("cnpj", cnpj) or cnpj

    # LinkedIn
    linkedin_url = buscar_linkedin(lead.get("nome", ""), lead.get("cidade", ""))

    # Pontuação comercial heurística; o modelo só será chamado após diagnóstico/priorização.
    lead_scoring = {**lead, "porte": porte, "situacao_cadastral": situacao}
    score_value, _digital_unused, score_reasons, *_ = calcular_scores(lead_scoring, {"site_verificado": False, "tecnico": {}})
    score_data = {"score_ia": score_value, "score_justificativa": "Pontuação comercial heurística baseada nos dados disponíveis: " + "; ".join(score_reasons), "mensagem_wpp": ""}

    db_exec(conn, """
        UPDATE leads SET
            cnpj                = %s,
            porte               = %s,
            socios              = %s,
            situacao_cadastral  = %s,
            linkedin_url        = %s,
            score_ia            = %s,
            score_justificativa = %s,
            mensagem_wpp        = %s,
            status              = 'enriquecido',
            enriched_at         = NOW(),
            updated_at          = NOW()
        WHERE id = %s
    """, (cnpj_ok, porte, json.dumps(socios), situacao, linkedin_url,
          score_data["score_ia"], score_data["score_ia"], score_data["score_justificativa"],
          score_data["mensagem_wpp"], lead_id))


@app.post("/enricher/enrich/{lead_id}")
async def enriquecer_lead(lead_id: int, user=Depends(get_current_user), conn=Depends(get_db)):
    lead = db_one(conn, "SELECT id FROM leads WHERE id=%s", (lead_id,))
    if not lead:
        raise HTTPException(404, "Lead não encontrado")
    db_exec(conn, "UPDATE leads SET status='enriquecendo', updated_at=NOW() WHERE id=%s", (lead_id,))
    try:
        await _processar_lead(lead_id, conn)
        return {"ok": True}
    except Exception as e:
        db_exec(conn, "UPDATE leads SET status='erro_enrichment', updated_at=NOW() WHERE id=%s", (lead_id,))
        raise HTTPException(500, str(e))


@app.post("/enricher/enrich-batch")
async def enriquecer_lote(
    cidade: Optional[str] = None,
    nicho:  Optional[str] = None,
    user=Depends(get_current_user),
    conn=Depends(get_db)
):
    filtros = ["status = 'pendente'"]
    params  = []
    if cidade: filtros.append("cidade ILIKE %s"); params.append(f"%{cidade}%")
    if nicho:  filtros.append("nicho  ILIKE %s"); params.append(f"%{nicho}%")
    where = "WHERE " + " AND ".join(filtros)
    leads = db_all(conn, f"SELECT id FROM leads {where}", params)

    processados = 0
    for lead in leads:
        lid = lead["id"]
        db_exec(conn, "UPDATE leads SET status='enriquecendo', updated_at=NOW() WHERE id=%s", (lid,))
        try:
            await _processar_lead(lid, conn)
            processados += 1
        except Exception as e:
            db_exec(conn, "UPDATE leads SET status='erro_enrichment', updated_at=NOW() WHERE id=%s", (lid,))

    return {"ok": True, "processados": processados, "total": len(leads)}


@app.get("/enricher/status/{lead_id}")
def status_enrichment(lead_id: int, user=Depends(get_current_user), conn=Depends(get_db)):
    lead = db_one(conn, "SELECT id, status, enriched_at, score_ia FROM leads WHERE id=%s", (lead_id,))
    if not lead:
        raise HTTPException(404, "Lead não encontrado")
    return dict(lead)


# ───────────────────────────────────────────────────────────────────
# INTELIGÊNCIA COMERCIAL — diagnóstico técnico, IA sob demanda e descoberta
# ───────────────────────────────────────────────────────────────────
def _json_safe(value, fallback=None):
    try: return json.loads(value) if value else (fallback if fallback is not None else {})
    except Exception: return fallback if fallback is not None else {}

async def _instagram_publico(lead):
    if lead.get("instagram_url"):
        return {"status":"informado","url":lead["instagram_url"],"atividade":"nao_verificada","evidencia":"URL cadastrada; conteúdo e frequência não foram auditados."}
    if not SERPER_API_KEY:
        return {"status":"nao_pesquisado","url":None,"atividade":"nao_verificada","evidencia":"Chave Serper não configurada."}
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            resp=await client.post("https://google.serper.dev/search",headers={"X-API-KEY":SERPER_API_KEY,"Content-Type":"application/json"},json={"q":f'"{lead.get("nome","")}" {lead.get("cidade","")} site:instagram.com'})
        if resp.status_code==200:
            for item in resp.json().get("organic",[]):
                link=item.get("link","")
                if re.search(r"instagram\.com/[^/?#]+",link,re.I) and not any(x in link for x in ("/p/","/reel/","/explore/")):
                    return {"status":"perfil_encontrado","url":link.split("?")[0],"atividade":"nao_verificada","evidencia":"Perfil localizado em busca pública; atividade e frequência não verificadas."}
        return {"status":"nao_encontrado","url":None,"atividade":"nao_verificada","evidencia":"Perfil correspondente não localizado; isso não comprova ausência de Instagram."}
    except Exception as exc:
        return {"status":"falha_na_pesquisa","url":None,"atividade":"nao_verificada","evidencia":f"Busca não concluída ({type(exc).__name__})."}

async def _gerar_recomendacao_ia(lead, diag, services, groq_key, model):
    if not groq_key:
        return {"status":"aguardando_ia","resumo":"Diagnóstico técnico salvo. Configure a chave Groq para gerar recomendação e abordagem.","servico":None,"mensagem":None,"tokens_estimados":0}
    system=("Você é analista comercial B2B da Leanttro. Use SOMENTE evidências fornecidas. Nunca invente orçamento, faturamento, equipe, atividade de Instagram, problemas ou intenção de compra. Escolha no máximo UM serviço do catálogo ou null. Se a evidência for insuficiente, diga isso. Responda somente JSON válido com as chaves resumo, oportunidade, servico, justificativa, mensagem. A mensagem deve ser curta, consultiva e não pode afirmar defeitos não verificados.")
    user_text=json.dumps({"empresa":{"nome":lead.get("nome"),"segmento":lead.get("nicho"),"cidade":lead.get("cidade"),"site":diag.get("site"),"instagram":diag.get("instagram"),"google":diag.get("google"),"evidencias":diag.get("evidencias")},"catalogo":[{"nome":x.get("nome"),"descricao":x.get("descricao"),"palavras_chave":x.get("palavras_chave")} for x in services if x.get("ativo")]},ensure_ascii=False)
    estimated=max(1,(len(system)+len(user_text))//4)
    try:
        raw=await chamar_groq(system,[{"role":"user","content":user_text}],groq_key,0.2,model)
        raw=re.sub(r"^```(?:json)?|```$","",raw.strip(),flags=re.I|re.M).strip()
        data=json.loads(raw)
        service=data.get("servico")
        if service in ("null","None",None): service=None
        elif service not in [x.get("nome") for x in services if x.get("ativo")]: service=None
        return {"status":"concluido","resumo":data.get("resumo",""),"oportunidade":data.get("oportunidade",""),"servico":service,"justificativa":data.get("justificativa",""),"mensagem":data.get("mensagem",""),"tokens_estimados":estimated}
    except Exception as exc:
        return {"status":"erro_ia","resumo":"Diagnóstico técnico salvo, mas a recomendação por IA não foi concluída.","erro":str(exc)[:220],"servico":None,"mensagem":None,"tokens_estimados":estimated}

@app.get("/opportunities")
def listar_oportunidades(user=Depends(get_current_user),conn=Depends(get_db)):
    rows=db_all(conn,"""SELECT l.*,d.score_digital AS score_digital, d.score_comercial AS score_comercial,
        d.recommended_service AS recommended_service,d.ai_summary,d.diagnosis_status,d.analyzed_at,d.approach_json
        FROM leads l LEFT JOIN digital_diagnoses d ON d.lead_id=l.id
        ORDER BY COALESCE(d.score_comercial,0) DESC,COALESCE(d.score_digital,0) DESC,l.created_at DESC LIMIT 300""")
    out=[]
    for row in rows:
        item=dict(row); item["approach"]=_json_safe(item.pop("approach_json",None),{}); out.append(item)
    return out

@app.get("/services")
def listar_servicos(user=Depends(get_current_user),conn=Depends(get_db)):
    return [dict(r) for r in db_all(conn,"SELECT * FROM service_catalog ORDER BY ativo DESC,nome")]

@app.put("/services")
def salvar_servicos(items:list[ServiceItemBody],user=Depends(get_current_user),conn=Depends(get_db)):
    for item in items:
        db_exec(conn,"""INSERT INTO service_catalog(nome,descricao,palavras_chave,ativo,updated_at)
            VALUES(%s,%s,%s,%s,CURRENT_TIMESTAMP) ON CONFLICT(nome) DO UPDATE SET
            descricao=excluded.descricao,palavras_chave=excluded.palavras_chave,ativo=excluded.ativo,updated_at=CURRENT_TIMESTAMP""",
            (item.nome.strip(),item.descricao or "",item.palavras_chave or "",1 if item.ativo else 0))
    return {"ok":True,"servicos":len(items)}

@app.post("/services")
def criar_ou_atualizar_servico(body:ServiceItemBody,user=Depends(get_current_user),conn=Depends(get_db)):
    db_exec(conn,"""INSERT INTO service_catalog(nome,descricao,ativo,palavras_chave,prioridade)
        VALUES(%s,%s,%s,%s,0) ON CONFLICT(nome) DO UPDATE SET descricao=excluded.descricao,
        ativo=excluded.ativo,palavras_chave=excluded.palavras_chave,updated_at=CURRENT_TIMESTAMP""",
        (body.nome.strip(),body.descricao or "",1 if body.ativo else 0,body.palavras_chave or ""))
    return {"ok":True}

@app.post("/leads/{lead_id}/diagnostico")
async def diagnosticar_lead(lead_id:int,user=Depends(get_current_user),conn=Depends(get_db)):
    row=db_one(conn,"SELECT * FROM leads WHERE id=%s",(lead_id,))
    if not row: raise HTTPException(404,"Lead não encontrado")
    lead=dict(row)
    site=await diagnosticar_site(lead.get("website"))
    instagram=await _instagram_publico(lead)
    if instagram.get("url") and not lead.get("instagram_url"):
        db_exec(conn,"UPDATE leads SET instagram_url=%s WHERE id=%s",(instagram["url"],lead_id))
    try: rating=float(lead.get("rating") or 0)
    except Exception: rating=0
    google={"rating":rating or None,"reviews_count":None,"telefone":lead.get("telefone") or lead.get("whatsapp"),"endereco":lead.get("endereco"),"maps_url":lead.get("maps_url"),"fonte":"dados coletados na busca de empresas"}
    evidence=[]
    for item in site.get("evidencias",[]): evidence.append({"origem":"site","item":item.get("item"),"resultado":item.get("resultado"),"evidencia":item.get("descricao")})
    evidence.append({"origem":"instagram","item":"Perfil público","resultado":instagram.get("status") in ("perfil_encontrado","informado"),"evidencia":instagram.get("evidencia")})
    evidence.append({"origem":"instagram","item":"Atividade e frequência","resultado":None,"evidencia":"Não verificadas; não inferir inatividade."})
    evidence.append({"origem":"google","item":"Avaliação pública","resultado":rating or None,"evidencia":f"Nota disponível: {rating}" if rating else "Nota não disponível nos dados coletados"})
    potential,digital,positive,gaps,service,reason=calcular_scores(lead,site)
    diag={"site":site,"instagram":instagram,"google":google,"evidencias":evidence,"pontos_positivos":positive,"oportunidades":gaps,"nota_metodologica":"Auditoria técnica da página inicial e dados públicos disponíveis. Não valida responsividade visual real, conteúdo privado do Instagram ou orçamento da empresa."}
    services=[dict(x) for x in db_all(conn,"SELECT * FROM service_catalog WHERE ativo=1 ORDER BY nome")]
    setting=db_one(conn,"SELECT * FROM prospector_settings WHERE usuario_id=%s",(user["id"],))
    limit=int(setting["limite_tokens_diario"]) if setting else 100000
    used_row=db_one(conn,"SELECT tokens_estimados FROM ai_usage_daily WHERE usuario_id=%s AND data=%s",(user["id"],date.today().isoformat()))
    used=int(used_row["tokens_estimados"] or 0) if used_row else 0
    model=(setting["modelo_economico"] if setting else "openai/gpt-oss-20b")
    # Estimativa conservadora antes da chamada: se exceder, não consome tokens.
    estimate=max(1,(len(json.dumps(diag,ensure_ascii=False))+len(json.dumps(services,ensure_ascii=False))+1000)//4)
    if potential < 40 or digital < 20:
        ai={"status":"nao_priorizado","resumo":"A verificação técnica foi salva. A IA não foi chamada porque os sinais atuais não justificam uma análise comercial aprofundada.","servico":service,"justificativa":reason,"mensagem":None,"tokens_estimados":0}
    elif used+estimate>limit:
        ai={"status":"limite_diario_atingido","resumo":"Diagnóstico técnico concluído; análise por IA adiada porque o limite diário foi atingido.","servico":service,"justificativa":reason,"mensagem":None,"tokens_estimados":0}
    else:
        ai=await _gerar_recomendacao_ia(lead,diag,services,get_groq_key(user),model)
    active_names={x.get("nome") for x in services if x.get("ativo")}
    if service not in active_names:
        service=next(iter(active_names),None)
        reason="Recomendação limitada aos serviços ativos no catálogo."
    if ai.get("servico") not in active_names:
        ai["servico"]=None
    diag["ai"]=ai
    chosen=ai.get("servico") or service
    db_exec(conn,"""INSERT INTO digital_diagnoses(lead_id,site_json,instagram_json,google_json,evidence_json,score_digital,score_comercial,recommended_service,diagnosis_status,ai_summary,approach_json,analyzed_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)
        ON CONFLICT(lead_id) DO UPDATE SET site_json=excluded.site_json,instagram_json=excluded.instagram_json,google_json=excluded.google_json,evidence_json=excluded.evidence_json,score_digital=excluded.score_digital,score_comercial=excluded.score_comercial,recommended_service=excluded.recommended_service,diagnosis_status=excluded.diagnosis_status,ai_summary=excluded.ai_summary,approach_json=excluded.approach_json,analyzed_at=CURRENT_TIMESTAMP""",
        (lead_id,json.dumps(site,ensure_ascii=False),json.dumps(instagram,ensure_ascii=False),json.dumps(google,ensure_ascii=False),json.dumps(evidence,ensure_ascii=False),digital,potential,chosen,ai.get("status"),ai.get("resumo"),json.dumps(ai,ensure_ascii=False)))
    lead_status="concluido" if (site.get("site_verificado") or not lead.get("website")) else "inconclusivo"
    db_exec(conn,"UPDATE leads SET score_comercial=%s,score_digital=%s,potential_score=%s,digital_score=%s,recommended_service=%s,recommendation_reason=%s,diagnosis_at=CURRENT_TIMESTAMP,diagnostic_at=CURRENT_TIMESTAMP,diagnostic_status=%s,opportunity_status=%s,evidence_json=%s,updated_at=CURRENT_TIMESTAMP WHERE id=%s",(potential,digital,potential,digital,chosen,ai.get("justificativa") or reason,lead_status,"pronta" if ai.get("status")=="concluido" else "diagnostico_concluido",json.dumps(evidence,ensure_ascii=False),lead_id))
    if ai.get("tokens_estimados"):
        db_exec(conn,"INSERT INTO ai_usage_daily(usuario_id,data,chamadas,tokens_estimados) VALUES(%s,%s,1,%s) ON CONFLICT(usuario_id,data) DO UPDATE SET chamadas=chamadas+1,tokens_estimados=tokens_estimados+excluded.tokens_estimados",(user["id"],date.today().isoformat(),ai["tokens_estimados"]))
    return {"lead_id":lead_id,"score_digital":digital,"score_comercial":potential,"potencial_comercial":potential,"oportunidade_digital":digital,"servico_recomendado":chosen,"justificativa_recomendacao":ai.get("justificativa") or reason,"pontos_positivos":positive,"oportunidades":gaps,"diagnostico":diag,"evidencias":evidence}

@app.get("/leads/{lead_id}/diagnostico")
def obter_diagnostico(lead_id:int,user=Depends(get_current_user),conn=Depends(get_db)):
    row=db_one(conn,"SELECT * FROM digital_diagnoses WHERE lead_id=%s",(lead_id,))
    if not row: raise HTTPException(404,"Diagnóstico ainda não realizado")
    data=dict(row)
    for key in ("site_json","instagram_json","google_json","evidence_json","approach_json"):
        target=key[:-5] if key.endswith("_json") else key
        data[target]=_json_safe(data.pop(key),[] if key=="evidence_json" else {})
    return data

@app.get("/ai/usage")
def consumo_ia(user=Depends(get_current_user),conn=Depends(get_db)):
    row=db_one(conn,"SELECT chamadas,tokens_estimados FROM ai_usage_daily WHERE usuario_id=%s AND data=%s",(user["id"],date.today().isoformat()))
    return dict(row) if row else {"chamadas":0,"tokens_estimados":0}

@app.get("/opportunities/summary")
def resumo_oportunidades(user=Depends(get_current_user), conn=Depends(get_db)):
    return {
      "total_leads": db_one(conn,"SELECT COUNT(*) n FROM leads")["n"],
      "diagnosticados": db_one(conn,"SELECT COUNT(*) n FROM digital_diagnoses")["n"],
      "alto_potencial": db_one(conn,"SELECT COUNT(*) n FROM digital_diagnoses WHERE COALESCE(score_comercial,0)>=65 AND COALESCE(score_digital,0)>=20")["n"],
      "aguardando_analise": db_one(conn,"SELECT COUNT(*) n FROM leads l LEFT JOIN digital_diagnoses d ON d.lead_id=l.id WHERE d.id IS NULL")["n"],
    }

@app.get("/analytics/intelligence")
def analytics_inteligencia(user=Depends(get_current_user),conn=Depends(get_db)):
    segmentos=db_all(conn,"""SELECT COALESCE(NULLIF(nicho,''),'Não informado') AS segmento,COUNT(*) AS empresas,
        ROUND(AVG(potential_score),1) AS media_potencial,ROUND(AVG(digital_score),1) AS media_oportunidade,
        SUM(CASE WHEN status='convertido' THEN 1 ELSE 0 END) AS convertidos
        FROM leads GROUP BY COALESCE(NULLIF(nicho,''),'Não informado') ORDER BY empresas DESC LIMIT 20""")
    servicos=db_all(conn,"""SELECT COALESCE(NULLIF(recommended_service,''),'Sem recomendação') AS servico,COUNT(*) AS empresas,
        SUM(CASE WHEN status='convertido' THEN 1 ELSE 0 END) AS convertidos
        FROM leads GROUP BY COALESCE(NULLIF(recommended_service,''),'Sem recomendação') ORDER BY empresas DESC LIMIT 20""")
    conversas=db_all(conn,"SELECT COALESCE(classificacao,'sem_classificacao') AS classificacao,COUNT(*) AS total FROM conversations GROUP BY classificacao ORDER BY total DESC")
    return {"segmentos":[dict(x) for x in segmentos],"servicos":[dict(x) for x in servicos],"conversas":[dict(x) for x in conversas],"nota":"Indicadores descritivos do histórico registrado. Não representam causalidade nem aprendizado automático do modelo."}

@app.get("/ai/settings")
def obter_config_inteligencia(user=Depends(get_current_user),conn=Depends(get_db)):
    row=db_one(conn,"SELECT * FROM prospector_settings WHERE usuario_id=%s",(user["id"],))
    if not row:
        db_exec(conn,"INSERT OR IGNORE INTO prospector_settings(usuario_id) VALUES(%s)",(user["id"],))
        row=db_one(conn,"SELECT * FROM prospector_settings WHERE usuario_id=%s",(user["id"],))
    return dict(row)

@app.put("/ai/settings")
def salvar_config_inteligencia(body:AISettingsBody,user=Depends(get_current_user),conn=Depends(get_db)):
    if body.limite_tokens_diario < 1000 or body.limite_tokens_diario > 10000000:
        raise HTTPException(400,"O limite deve ficar entre 1.000 e 10.000.000 tokens")
    db_exec(conn,"""INSERT INTO prospector_settings(usuario_id,limite_tokens_diario,modelo_economico,modelo_avancado)
        VALUES(%s,%s,%s,%s) ON CONFLICT(usuario_id) DO UPDATE SET limite_tokens_diario=excluded.limite_tokens_diario,
        modelo_economico=excluded.modelo_economico,modelo_avancado=excluded.modelo_avancado,updated_at=CURRENT_TIMESTAMP""",
        (user["id"],body.limite_tokens_diario,body.modelo_economico,body.modelo_avancado))
    return {"ok":True}

@app.post("/leads/{lead_id}/opt-out")
def opt_out_lead(lead_id:int,user=Depends(get_current_user),conn=Depends(get_db)):
    lead=db_one(conn,"SELECT telefone,whatsapp FROM leads WHERE id=%s",(lead_id,))
    if not lead: raise HTTPException(404,"Lead não encontrado")
    telefone=re.sub(r"\D","",lead["whatsapp"] or lead["telefone"] or "")
    if telefone:
        db_exec(conn,"INSERT INTO whatsapp_suppression(usuario_id,telefone,motivo) VALUES(%s,%s,'bloqueio_manual') ON CONFLICT(usuario_id,telefone) DO NOTHING",(user["id"],telefone))
        db_exec(conn,"INSERT INTO global_suppression(telefone,motivo,origem) VALUES(%s,'opt_out','bloqueio_manual') ON CONFLICT(telefone) DO NOTHING",(telefone,))
        db_exec(conn,"UPDATE leads SET opt_out=1,status='nao_contatar' WHERE id=%s",(lead_id,))
    return {"ok":True,"bloqueado":bool(telefone)}

@app.get("/discovery-rules")
def listar_regras_descoberta(user=Depends(get_current_user),conn=Depends(get_db)):
    return [dict(x) for x in db_all(conn,"SELECT * FROM discovery_rules WHERE usuario_id=%s ORDER BY id DESC",(user["id"],))]

@app.post("/discovery-rules")
def criar_regra_descoberta(body:DiscoveryRuleBody,user=Depends(get_current_user),conn=Depends(get_db)):
    row=db_exec(conn,"INSERT INTO discovery_rules(usuario_id,nome,nicho,cidade,bairro,intervalo_horas,ativo) VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING *",(user["id"],body.nome,body.nicho,body.cidade,body.bairro,max(1,min(168,body.intervalo_horas or 24)),1 if body.ativo else 0))
    return dict(row)

@app.patch("/discovery-rules/{rule_id}/status")
def atualizar_status_regra_descoberta(rule_id:int,body:DiscoveryRuleStatusBody,user=Depends(get_current_user),conn=Depends(get_db)):
    row=db_one(conn,"SELECT id FROM discovery_rules WHERE id=%s AND usuario_id=%s",(rule_id,user["id"]))
    if not row: raise HTTPException(404,"Regra não encontrada")
    db_exec(conn,"UPDATE discovery_rules SET ativo=%s WHERE id=%s AND usuario_id=%s",(1 if body.ativo else 0,rule_id,user["id"]))
    return {"ok":True,"ativo":body.ativo}

@app.post("/discovery-rules/{rule_id}/run")
async def executar_regra_descoberta(rule_id:int,user=Depends(get_current_user),conn=Depends(get_db)):
    rule=db_one(conn,"SELECT * FROM discovery_rules WHERE id=%s AND usuario_id=%s",(rule_id,user["id"]))
    if not rule: raise HTTPException(404,"Regra não encontrada")
    body=LeadSearchBody(nicho=rule["nicho"],cidade=rule["cidade"],bairro=rule["bairro"] or "")
    # Reutiliza a mesma busca já existente para deduplicar e registrar os resultados.
    result=await buscar_leads(body,user,conn)
    db_exec(conn,"UPDATE discovery_rules SET ultima_execucao=CURRENT_TIMESTAMP WHERE id=%s",(rule_id,))
    return {"ok":True,"resultado":result}

# ─────────────────────────────────────────
#  ROUTES — CHATBOT IA (NL → SQL)
# ─────────────────────────────────────────

SISTEMA_CONHECIMENTO = """
Você é o assistente do Prospector IA, um sistema de prospecção e vendas via WhatsApp com inteligência artificial.
Responda dúvidas sobre o sistema de forma clara, direta e em português.

═══════════════════════════════════════
 VISÃO GERAL DO SISTEMA
═══════════════════════════════════════
O Prospector IA automatiza a prospecção de clientes pelo WhatsApp. A IA entra em contato com leads, mantém conversas de vendas, faz follow-ups automáticos e você acompanha tudo em tempo real.

═══════════════════════════════════════
 MÓDULOS DO SISTEMA
═══════════════════════════════════════

1. CONTATOS
   - Cadastre manualmente ou importe via CSV
   - Campos: nome, telefone, empresa, cargo, notas
   - Status possíveis: pendente, em_contato, convertido, perdido
   - O sistema só responde contatos cadastrados — desconhecidos são ignorados automaticamente

2. CAMPANHAS
   - Crie uma campanha, adicione contatos e dispare
   - A IA envia a mensagem de abertura automaticamente para cada contato
   - Velocidade configurável (intervalo entre envios em segundos)
   - Status da campanha: rascunho, ativa, pausada, concluída
   - Após o disparo, follow-ups automáticos são agendados

3. CONVERSAS
   - Cada contato que responde gera uma conversa
   - Modo IA: a IA responde automaticamente
   - Modo Manual: você assume o controle e a IA para de responder
   - Para alternar entre modos, clique no botão de modo na conversa
   - O histórico completo fica salvo

4. CONFIGURAÇÃO DA IA (AI Config)
   - Persona: nome e personalidade da IA (ex: "Spencer")
   - Prompt do sistema: instruções personalizadas de comportamento
   - Produto: nome, descrição e preço do que você vende
   - Horário de funcionamento: a IA só responde dentro do horário definido
   - Delay entre mensagens: tempo de espera antes de responder (simula humano)
   - Gatilhos de parada: palavras que encerram a conversa (ex: "não quero", "para")
   - Mídia de abertura: imagem/vídeo enviado junto com a primeira mensagem
   - Mídia de fechamento: enviada quando o lead demonstra interesse
   - Follow-ups: quantidade e intervalo (em horas) entre tentativas automáticas
   - Modelo de IA: openai/gpt-oss-20b (rápido) ou openai/gpt-oss-120b (mais capaz)
   - Temperatura: controla criatividade da IA (0 = conservador, 1 = criativo)

5. LEADS (Prospecção Automática)
   - Busca empresas no Google Maps por nicho e cidade
   - Enriquece com dados da ReceitaWS (CNPJ, porte, sócios)
   - Gera score de 0-100 com justificativa via IA
   - Gera mensagem personalizada de WhatsApp para cada lead
   - Status: pendente → enriquecendo → enriquecido → contato_enviado → convertido/perdido

6. ANALYTICS
   - Painel com métricas diárias: mensagens enviadas, recebidas, leads abordados
   - Acompanhe o desempenho das campanhas em tempo real

7. CHATBOT IA (este assistente)
   - Faça perguntas em linguagem natural sobre seus dados
   - Exemplos: "quantos leads tenho?", "quais contatos estão em contato?", "leads de São Paulo com score acima de 70"
   - Também responde dúvidas sobre como usar o sistema

═══════════════════════════════════════
 PERGUNTAS FREQUENTES
═══════════════════════════════════════

P: Como a IA sabe com quem falar?
R: Ela só responde contatos cadastrados no sistema. Se um número desconhecido mandar mensagem, é ignorado.

P: O que acontece quando alguém responde "não quero"?
R: A conversa é encerrada automaticamente e o contato marcado como "perdido".

P: Posso pausar a IA em uma conversa específica?
R: Sim. Entre na conversa e mude para Modo Manual. A IA para de responder e você assume.

P: Como funciona o follow-up?
R: Após o disparo inicial, o sistema agenda automaticamente mensagens de retorno para quem não respondeu, no intervalo configurado (padrão: 24h).

P: A IA responde fora do horário configurado?
R: Não. Fora do horário definido em AI Config, as mensagens chegam mas a IA não responde.

P: Como importar contatos?
R: Na tela de Contatos, use o botão de importar CSV. O arquivo deve ter colunas: nome, telefone (obrigatórios), empresa, cargo, notas (opcionais).

P: O que é o score de leads?
R: Uma pontuação de 0-100 gerada pela IA com base nos dados do CNPJ, porte da empresa, situação cadastral e nicho. Quanto maior, mais qualificado o lead.

P: Posso usar minha própria chave Groq?
R: Sim. Em Configurações, ative "Usar IA própria" e insira sua chave da Groq.

Se a pergunta for sobre dados do banco (quantos leads, listar contatos, etc.), responda que vai consultar os dados.
Se não souber responder, diga que não tem essa informação disponível.
"""

@app.post("/chatbot/query")
async def chatbot_query(body: ChatbotQueryBody, user=Depends(get_current_user), conn=Depends(get_db)):
    pergunta = body.pergunta.strip()

    # ── Passo 1: detecta se é dúvida sobre o sistema ou consulta de dados ──
    classificador = """Classifique a pergunta abaixo em uma das duas categorias e responda APENAS com uma palavra:
- SISTEMA: dúvida sobre como funciona, configurar ou usar o sistema
- DADOS: consulta sobre dados reais (leads, contatos, campanhas, números, listas)

Exemplos SISTEMA: "como criar uma campanha", "o que é follow-up", "como funciona a IA", "o que é score"
Exemplos DADOS: "quantos leads tenho", "listar contatos", "leads de SP", "qual campanha tem mais enviados"

Responda APENAS: SISTEMA ou DADOS"""

    try:
        categoria = await chamar_groq(classificador, [{"role": "user", "content": pergunta}], GROQ_API_KEY, 0.0, "openai/gpt-oss-20b")
        categoria = categoria.strip().upper()
    except Exception:
        categoria = "DADOS"

    # ── Passo 2a: pergunta sobre o sistema → responde com conhecimento ──
    if "SISTEMA" in categoria:
        try:
            resposta = await chamar_groq(SISTEMA_CONHECIMENTO, [{"role": "user", "content": pergunta}], GROQ_API_KEY, 0.4, "openai/gpt-oss-20b")
            return {"resposta": resposta, "sql": None, "total": None}
        except Exception as e:
            raise HTTPException(500, f"Erro ao responder: {str(e)}")

    # ── Passo 2b: consulta de dados → gera SQL e executa ──
    system_sql = """Você é um assistente de banco de dados. Converta perguntas em linguagem natural para SQL compatível com SQLite.

Tabelas disponíveis:

leads: id, nome, telefone, endereco, bairro, cidade, nicho, place_id, maps_url, website, rating,
       lat, lng, cnpj, porte, socios, situacao_cadastral, linkedin_url,
       score_ia, score_justificativa, mensagem_wpp, status, enriched_at, created_at, updated_at
  Status possíveis: pendente, enriquecendo, enriquecido, score_gerado, contato_enviado, convertido, perdido, erro_enrichment

contacts: id, usuario_id, nome, telefone, empresa, cargo, notas, status, criado_em, atualizado_em
  Status possíveis: pendente, em_contato, convertido, perdido

conversations: id, usuario_id, contact_id, campaign_id, jid, status, modo, criado_em, atualizado_em
  Status possíveis: ativa, encerrada

campaigns: id, usuario_id, nome, status, velocidade, enviados, criado_em, atualizado_em
  Status possíveis: rascunho, ativa, pausada, concluída

messages: id, conversation_id, role, content, timestamp
  role: user, assistant

Regras OBRIGATÓRIAS:
- Retorne APENAS o SQL, sem markdown, sem explicação, sem ponto-e-vírgula no final
- Para SELECT: sempre inclua LIMIT 50
- Para UPDATE: use apenas UPDATE leads SET ... WHERE id = X
- NUNCA gere DELETE, DROP, TRUNCATE, ALTER
- Se não entender a pergunta, retorne: SELECT 'Não entendi a pergunta' as resposta"""

    try:
        sql = await chamar_groq(system_sql, [{"role": "user", "content": pergunta}], GROQ_API_KEY, 0.1, "openai/gpt-oss-120b")
        sql = sql.strip().rstrip(";")

        sql_upper = sql.upper()
        for cmd in ["DROP", "DELETE", "TRUNCATE", "ALTER", "CREATE", "INSERT"]:
            if cmd in sql_upper:
                raise HTTPException(400, "Comando não permitido")

        cur = conn.cursor()
        cur.execute(adapt_sql(sql))

        if sql_upper.strip().startswith("SELECT"):
            rows      = cur.fetchall()
            colunas   = [desc[0] for desc in cur.description]
            resultado = [dict(zip(colunas, row)) for row in rows]
            conn.commit()

            resposta_sql = json.dumps(resultado[:10], ensure_ascii=False, default=str)
            system2  = "Você é um assistente. Responda a pergunta do usuário com base nos dados fornecidos. Seja direto e claro, em português."
            contexto = f"Pergunta: {pergunta}\nDados: {resposta_sql}"
            resposta = await chamar_groq(system2, [{"role": "user", "content": contexto}], GROQ_API_KEY, 0.5, "openai/gpt-oss-20b")

            return {"sql": sql, "resultado": resultado, "resposta": resposta, "total": len(resultado)}
        else:
            conn.commit()
            return {"sql": sql, "resposta": "Operação executada com sucesso!", "total": cur.rowcount}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Erro ao executar: {str(e)}")
