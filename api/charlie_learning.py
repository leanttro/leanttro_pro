"""Charlie's English — inteligência pedagógica inicial (Fase 2.1).
Carregado pela aplicação FastAPI existente e usa o SQLite exclusivo do Charlie.
"""
from __future__ import annotations
import json, os, re, sqlite3
from pathlib import Path
from typing import Any
import httpx

DB_PATH = os.getenv("CHARLIE_DB_PATH", "/data/charlie.sqlite")
GROQ_API_KEY = os.getenv("CHARLIE_GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("CHARLIE_GROQ_MODEL", "llama-3.3-70b-versatile").strip()
GROQ_API_URL = os.getenv("CHARLIE_GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions").strip()
LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")
QUESTIONS = [
    {"skill":"communication", "prompt":"Let's start easy! Please introduce yourself in English. Tell me your name, where you are from, and one thing you like. Pode responder com frases simples."},
    {"skill":"grammar_vocabulary", "prompt":"Great! Now tell me about your daily routine. What do you usually do in the morning? Try to write two or three sentences in English."},
    {"skill":"grammar_writing", "prompt":"Let's talk about the past. What did you do yesterday or last weekend? Write a few sentences. If you don't know how, try your best!"},
    {"skill":"grammar_vocabulary", "prompt":"Nice work! What are you going to do next weekend? Tell me about your plans in English."},
    {"skill":"reading_comprehension", "prompt":"Read this: 'Anna missed the bus, so she called her friend and asked for a ride. She arrived at work ten minutes late.' Why was Anna late? Answer in English or Portuguese."},
    {"skill":"communication", "prompt":"Final question! Imagine you are visiting another country. You meet someone at a café. What would you say to start a conversation? Write a short dialogue in English."},
]

def _connect() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20); conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL"); conn.execute("PRAGMA busy_timeout=20000"); conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_learning_db() -> None:
    """Migração aditiva: não remove nem altera tabelas antigas do Charlie."""
    conn = _connect()
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS learning_profiles (
          jid TEXT PRIMARY KEY, student_name TEXT NOT NULL DEFAULT '',
          english_level TEXT NOT NULL DEFAULT 'não_avaliado', level_confidence TEXT NOT NULL DEFAULT 'low',
          learning_goal TEXT NOT NULL DEFAULT '', availability TEXT NOT NULL DEFAULT '',
          preferred_explanation TEXT NOT NULL DEFAULT 'adaptativo', profile_status TEXT NOT NULL DEFAULT 'new',
          strengths_json TEXT NOT NULL DEFAULT '[]', focus_areas_json TEXT NOT NULL DEFAULT '[]',
          skill_levels_json TEXT NOT NULL DEFAULT '{}', last_assessment_at TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS learning_assessments (
          id INTEGER PRIMARY KEY AUTOINCREMENT, jid TEXT NOT NULL, assessment_type TEXT NOT NULL DEFAULT 'initial',
          status TEXT NOT NULL DEFAULT 'in_progress', current_question INTEGER NOT NULL DEFAULT 0,
          answers_json TEXT NOT NULL DEFAULT '[]', result_json TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          completed_at TEXT, FOREIGN KEY(jid) REFERENCES learning_profiles(jid) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_learning_assessments_jid ON learning_assessments(jid, id DESC);
        CREATE TABLE IF NOT EXISTS learning_skill_progress (
          id INTEGER PRIMARY KEY AUTOINCREMENT, jid TEXT NOT NULL, skill TEXT NOT NULL,
          estimated_level TEXT, confidence TEXT NOT NULL DEFAULT 'low', evidence_count INTEGER NOT NULL DEFAULT 0,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(jid, skill),
          FOREIGN KEY(jid) REFERENCES learning_profiles(jid) ON DELETE CASCADE
        );
        """); conn.commit()
    finally: conn.close()

def ensure_profile(jid: str, student_name: str = "") -> None:
    init_learning_db(); conn = _connect()
    try:
        conn.execute("""INSERT INTO learning_profiles(jid, student_name) VALUES (?, ?)
          ON CONFLICT(jid) DO UPDATE SET student_name=CASE WHEN excluded.student_name<>'' THEN excluded.student_name ELSE learning_profiles.student_name END,
          updated_at=CURRENT_TIMESTAMP""", (jid, student_name[:100])); conn.commit()
    finally: conn.close()

def get_profile(jid: str) -> dict[str, Any] | None:
    init_learning_db(); conn = _connect()
    try:
        row = conn.execute("SELECT * FROM learning_profiles WHERE jid=?", (jid,)).fetchone()
        if not row: return None
        data = dict(row)
        for key in ("strengths_json", "focus_areas_json", "skill_levels_json"):
            try: data[key[:-5]] = json.loads(data[key] or ("{}" if key == "skill_levels_json" else "[]"))
            except (TypeError, json.JSONDecodeError): data[key[:-5]] = {} if key == "skill_levels_json" else []
        return data
    finally: conn.close()

def get_learning_context(jid: str) -> str:
    p = get_profile(jid)
    if not p:
        return "PERFIL PEDAGÓGICO: ainda não existe. Não invente nível nem histórico. Se fizer sentido, ofereça um nivelamento curto, sem pressionar o aluno."
    return ("PERFIL PEDAGÓGICO PERSISTENTE (SQLite):\n"
      f"Nível estimado: {p['english_level']}; status: {p['profile_status']}; habilidades: {json.dumps(p['skill_levels'], ensure_ascii=False)}.\n"
      f"Pontos fortes: {json.dumps(p['strengths'], ensure_ascii=False)}. Prioridades: {json.dumps(p['focus_areas'], ensure_ascii=False)}.\n"
      "Adapte exemplos e dificuldade a esse perfil. Não declare progresso novo sem avaliação.")

def _active(conn: sqlite3.Connection, jid: str):
    return conn.execute("SELECT * FROM learning_assessments WHERE jid=? AND status='in_progress' ORDER BY id DESC LIMIT 1", (jid,)).fetchone()

def start_diagnostic(jid: str, student_name: str = "") -> str:
    ensure_profile(jid, student_name); conn = _connect()
    try:
        active = _active(conn, jid)
        if active: return "We can continue your level check!\n\n" + QUESTIONS[min(int(active['current_question']), len(QUESTIONS)-1)]['prompt']
        conn.execute("INSERT INTO learning_assessments(jid, assessment_type, status, current_question, answers_json) VALUES (?, 'initial', 'in_progress', 0, '[]')", (jid,))
        conn.execute("UPDATE learning_profiles SET profile_status='assessing', updated_at=CURRENT_TIMESTAMP WHERE jid=?", (jid,)); conn.commit()
        return "Awesome! Let's discover your English level. 😊\nI'll ask you a few short questions. Don't worry about mistakes — they help me understand how to teach you. You can answer in English, and use Portuguese if you get stuck.\n\n" + QUESTIONS[0]['prompt']
    finally: conn.close()

async def _evaluate_answers(answers: list[dict[str, str]]) -> dict[str, Any]:
    if not GROQ_API_KEY:
        return {"english_level":"não_avaliado", "level_confidence":"low", "strengths":[], "focus_areas":["Concluir avaliação quando a IA estiver configurada"], "skill_levels":{}, "summary_pt":"Recebi suas respostas, mas não consegui concluir a avaliação automática porque a IA não está configurada."}
    system = ("You are a careful English placement assessor aligned to CEFR A1-C2. Assess only evidence in answers; do not overestimate. Short/Portuguese answers are not proof of low ability; mark uncertainty. Return ONLY JSON: english_level (A1-C2 or não_avaliado), level_confidence (low/medium/high), strengths (Portuguese string array), focus_areas (Portuguese string array), skill_levels (object with grammar_vocabulary, writing, reading_comprehension, communication; values A1-C2 or não_avaliado), summary_pt (short Portuguese explanation). Informal estimate, not certification.")
    async with httpx.AsyncClient(timeout=45) as client:
        response = await client.post(GROQ_API_URL, headers={"Authorization":f"Bearer {GROQ_API_KEY}","Content-Type":"application/json"}, json={"model":GROQ_MODEL,"messages":[{"role":"system","content":system},{"role":"user","content":json.dumps(answers,ensure_ascii=False)}],"temperature":0.1,"max_tokens":700,"response_format":{"type":"json_object"}})
    response.raise_for_status(); result = json.loads(response.json()["choices"][0]["message"]["content"])
    level = str(result.get("english_level","não_avaliado")).upper(); result["english_level"] = level if level in LEVELS else "não_avaliado"
    if result.get("level_confidence") not in ("low","medium","high"): result["level_confidence"] = "low"
    for k in ("strengths","focus_areas"):
        if not isinstance(result.get(k),list): result[k] = []
    if not isinstance(result.get("skill_levels"),dict): result["skill_levels"] = {}
    result["summary_pt"] = str(result.get("summary_pt","Avaliação concluída."))[:1200]
    return result

async def process_diagnostic_answer(jid: str, answer: str) -> str | None:
    conn = _connect()
    try:
        active = _active(conn,jid)
        if not active: return None
        answers = json.loads(active['answers_json'] or '[]'); idx = int(active['current_question'])
        if idx >= len(QUESTIONS): return None
        answers.append({"question":QUESTIONS[idx]['prompt'],"answer":answer[:3000],"skill":QUESTIONS[idx]['skill']}); next_idx=idx+1
        conn.execute("UPDATE learning_assessments SET answers_json=?, current_question=? WHERE id=?",(json.dumps(answers,ensure_ascii=False),next_idx,active['id'])); conn.commit()
        if next_idx < len(QUESTIONS): return "Thanks! 👍\n\n" + QUESTIONS[next_idx]['prompt']
        assessment_id = active['id']
    finally: conn.close()
    try:
        result = await _evaluate_answers(answers)
    except Exception:
        # Não deixa um diagnóstico preso na pergunta final se o provedor falhar.
        conn = _connect()
        try:
            conn.execute("UPDATE learning_assessments SET status='evaluation_error' WHERE id=?", (assessment_id,))
            conn.execute("UPDATE learning_profiles SET profile_status='new', updated_at=CURRENT_TIMESTAMP WHERE jid=?", (jid,))
            conn.commit()
        finally:
            conn.close()
        return ("Recebi suas respostas! Tive um problema ao concluir a avaliação automática. "
                "Nada foi perdido; quando quiser, envie *começar nivelamento* para tentar novamente. 💚")
    conn = _connect()
    try:
        conn.execute("UPDATE learning_assessments SET status='completed', result_json=?, completed_at=CURRENT_TIMESTAMP WHERE id=?",(json.dumps(result,ensure_ascii=False),assessment_id))
        conn.execute("""UPDATE learning_profiles SET english_level=?, level_confidence=?, profile_status='active', strengths_json=?, focus_areas_json=?, skill_levels_json=?, last_assessment_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE jid=?""",(result['english_level'],result['level_confidence'],json.dumps(result['strengths'],ensure_ascii=False),json.dumps(result['focus_areas'],ensure_ascii=False),json.dumps(result['skill_levels'],ensure_ascii=False),jid))
        for skill, level in result['skill_levels'].items():
            level = str(level).upper(); level = level if level in LEVELS else 'não_avaliado'
            conn.execute("""INSERT INTO learning_skill_progress(jid,skill,estimated_level,confidence,evidence_count) VALUES(?,?,?,?,1)
              ON CONFLICT(jid,skill) DO UPDATE SET estimated_level=excluded.estimated_level, confidence=excluded.confidence, evidence_count=learning_skill_progress.evidence_count+1, updated_at=CURRENT_TIMESTAMP""",(jid,str(skill)[:80],level,result['level_confidence']))
        conn.commit()
    finally: conn.close()
    strengths=result['strengths'][:4]; focus=result['focus_areas'][:4]
    return ("Diagnostic complete! 🎉\n\n"+result['summary_pt']+f"\n\nSeu nível estimado: *{result['english_level']}* (confiança: {result['level_confidence']}).\nPontos fortes: {', '.join(strengths) if strengths else 'ainda precisamos observar melhor'}.\nVamos trabalhar: {', '.join(focus) if focus else 'prática geral e consolidação'}.\n\nEsse resultado é uma estimativa inicial, não uma certificação. A partir de agora vou adaptar nossas práticas ao seu perfil. 💚")

def cancel_diagnostic(jid: str) -> bool:
    conn=_connect()
    try:
        cur=conn.execute("UPDATE learning_assessments SET status='cancelled' WHERE jid=? AND status='in_progress'",(jid,))
        conn.execute("UPDATE learning_profiles SET profile_status='new', updated_at=CURRENT_TIMESTAMP WHERE jid=? AND profile_status='assessing'",(jid,)); conn.commit(); return cur.rowcount>0
    finally: conn.close()

def is_start_diagnostic_request(text: str) -> bool:
    normalized=re.sub(r"\s+"," ",text.lower()).strip()
    return any(x in normalized for x in ("começar nivelamento","comecar nivelamento","teste de nível","teste de nivel","descobrir meu nível","descobrir meu nivel","avaliar meu inglês","avaliar meu ingles","quero fazer o teste","start level test","check my level","english level test"))

def is_cancel_diagnostic_request(text: str) -> bool:
    return text.lower().strip() in {"cancelar nivelamento","parar teste","cancel test","stop test"}
