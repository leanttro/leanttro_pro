import { makeWASocket, useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion, downloadMediaMessage, normalizeMessageContent } from '@whiskeysockets/baileys'
import { Boom } from '@hapi/boom'
import axios from 'axios'
import qrcode from 'qrcode-terminal'
import QRCode from 'qrcode'
import pino from 'pino'
import express from 'express'
import cors from 'cors'
import { createServer } from 'http'
import { Server } from 'socket.io'
import { createClient } from 'redis'
import fs from 'fs'
import path from 'path'
import os from 'os'

// ── Silencia logs do libsignal que imprimem material de sessão (chaves) ──
const _ruido = /^(Closing session|Opening session|Removing old closed session|Closing open session|Migrating session|Session already (closed|open))/i
for (const nivel of ['log', 'info', 'warn']) {
    const original = console[nivel].bind(console)
    console[nivel] = (...args) => {
        if (typeof args[0] === 'string' && _ruido.test(args[0])) return
        original(...args)
    }
}

// ── Armazenamento p/ reenvio (getMessage) e contador de retries ──
const msgStore = new Map()
const _retry = new Map()
const retryCache = {
    get: (k) => _retry.get(k),
    set: (k, v) => { _retry.set(k, v) },
    del: (k) => { _retry.delete(k) },
    flushAll: () => _retry.clear()
}

const app = express()
app.use(cors())
app.use(express.json({ limit: '50mb' }))

// Charlie's English: relay opcional e independente.
const WHATSAPP_ROLE = (process.env.WHATSAPP_ROLE || 'prospector').trim().toLowerCase()
const CHARLIE_WEBHOOK_URL = (process.env.CHARLIE_WEBHOOK_URL || '').trim()
const CHARLIE_WEBHOOK_TOKEN = (process.env.CHARLIE_WEBHOOK_TOKEN || '').trim()
const AUTH_DIR = process.env.AUTH_DIR || (WHATSAPP_ROLE === 'charlie' ? 'auth_charlie' : 'auth_info_final')

console.log(`📲 WhatsApp role=${WHATSAPP_ROLE} | auth=${AUTH_DIR} | CharlieWebhook=${CHARLIE_WEBHOOK_URL ? 'OK' : 'AUSENTE'}`)

function isConnectedAdmin(metadata, sock) {
    const ownIds = new Set([sock?.user?.id, sock?.user?.lid].filter(Boolean).map(x => String(x).replace(/:\d+@/, '@')))
    return (metadata?.participants || []).some(p => {
        const ids = [p.id, p.phoneNumber, p.lid].filter(Boolean).map(x => String(x).replace(/:\d+@/, '@'))
        return ids.some(id => ownIds.has(id)) && (p.admin === 'admin' || p.admin === 'superadmin')
    })
}

const httpServer = createServer(app)
const io = new Server(httpServer, {
    cors: { origin: '*', methods: ["GET", "POST"] }
})

// =====================================================================
// AUTOCURA DE SESSÃO
// =====================================================================
const AUTOCURA = process.env.AUTOCURA === '1'
const AUTOCURA_LIMITE = parseInt(process.env.AUTOCURA_LIMITE || '8')
const AUTOCURA_JANELA_MS = 3 * 60 * 1000
const AUTOCURA_COOLDOWN_MS = 5 * 60 * 1000
let falhasDecrypt = []
let curasFeitas = []
let ultimaCura = 0
let problemaSessao = false

function registrarFalhaDecrypt(origem) {
    if (!AUTOCURA) return
    const agora = Date.now()
    falhasDecrypt = falhasDecrypt.filter(t => agora - t < AUTOCURA_JANELA_MS)
    falhasDecrypt.push(agora)
    if (falhasDecrypt.length >= AUTOCURA_LIMITE && agora - ultimaCura > AUTOCURA_COOLDOWN_MS) {
        console.log(`🩹 AUTOCURA: ${falhasDecrypt.length} falhas de descriptografia em 3 min (${origem}). Limpando sessões Signal...`)
        autoCurar()
    }
}

function autoCurar() {
    const agora = Date.now()
    ultimaCura = agora
    falhasDecrypt = []
    curasFeitas = curasFeitas.filter(t => agora - t < 30 * 60 * 1000)
    curasFeitas.push(agora)
    if (curasFeitas.length >= 3) {
        problemaSessao = true
        console.error('🚨 AUTOCURA já rodou 3x em 30 min e o erro continua. Faça POST /logout e escaneie o QR de novo (e confira se há DUAS instâncias do bot rodando).')
    }
    limparSessoesCripto()
    reiniciarSocket('autocura')
}

// Logger do Baileys
const logStream = {
    write(line) {
        try {
            const o = JSON.parse(line)
            if (o && o.msg === 'failed to decrypt message'
                && /Bad MAC/i.test(o.err?.message || '')
                && !o.key?.fromMe && !String(o.key?.remoteJid || '').endsWith('@g.us')) {
                registrarFalhaDecrypt('baileys')
            }
        } catch (e) {}
        process.stdout.write(line)
    }
}
const baileysLogger = pino({ level: process.env.BAILEYS_LOG_LEVEL || 'warn' }, logStream)

// Nunca deixa o processo cair por erro solto
process.on('unhandledRejection', (e) => console.error('unhandledRejection:', e?.message || e))
process.on('uncaughtException', (e) => console.error('uncaughtException:', e?.message || e))

// ── Trava de instância ──
const HOST = process.env.HOSTNAME || os.hostname()
const LOCK_FILE = () => path.join(AUTH_DIR, '.instance.lock')
let lockTimer = null

function lerLock() {
    try { return JSON.parse(fs.readFileSync(LOCK_FILE(), 'utf8')) } catch (e) { return null }
}

function escreverLock() {
    try { fs.writeFileSync(LOCK_FILE(), JSON.stringify({ host: HOST, ts: Date.now() })) } catch (e) {}
}

async function aguardarLock() {
    const limite = Date.now() + 90000
    while (Date.now() < limite) {
        const l = lerLock()
        if (!l || l.host === HOST || Date.now() - l.ts > 15000) break
        console.log(`🔒 Outra instância (${l.host}) está usando a sessão. Aguardando ela encerrar...`)
        await new Promise(r => setTimeout(r, 3000))
    }
    escreverLock()
    if (!lockTimer) lockTimer = setInterval(escreverLock, 5000)
}

function liberarLock() {
    try { if (lockTimer) clearInterval(lockTimer) } catch (e) {}
    try {
        const l = lerLock()
        if (l && l.host === HOST) fs.rmSync(LOCK_FILE(), { force: true })
    } catch (e) {}
}

async function desligar() {
    console.log('Encerrando com segurança...')
    try { currentSock?.end(undefined) } catch (e) {}
    await new Promise(r => setTimeout(r, 800))
    liberarLock()
    process.exit(0)
}

process.on('SIGTERM', desligar)
process.on('SIGINT', desligar)

// ── REDIS ──
const redisClient = createClient({ url: process.env.REDIS_URL || 'redis://redis:6379' })
redisClient.connect().catch(e => console.error('Redis connect error:', e))

async function salvarQRnoRedis(qrBase64) {
    try { await redisClient.set(`baileys:${WHATSAPP_ROLE}:qr`, qrBase64, { EX: 60 }) } catch(e) {}
}

async function limparQRnoRedis() {
    try { await redisClient.del(`baileys:${WHATSAPP_ROLE}:qr`) } catch(e) {}
}

const TYPEBOT_URL = process.env.TYPEBOT_URL

// ── Transcrição de áudio ──
const TRANSCREVER_AUDIOS = process.env.TRANSCREVER_AUDIOS !== '0'
const TRANSCRICAO_CABECALHO = process.env.TRANSCRICAO_CABECALHO || '🤖 *TRANSCRIÇÃO IA* — seu áudio, por escrito:'
const AUDIO_URL = (process.env.API_WEBHOOK_URL || 'http://api:8000/webhook/mensagem').replace('/webhook/mensagem', '/webhook/audio')
const audiosJaTratados = new Set()

// ── Módulo Salesforce (opt-in): desligado por padrão; sem SALESFORCE_AUDIO=1 nada muda ──
const SALESFORCE_WEBHOOK_TOKEN = process.env.SALESFORCE_WEBHOOK_TOKEN || ''
const SALESFORCE_AUDIO = process.env.SALESFORCE_AUDIO === '1' && WHATSAPP_ROLE === 'prospector'
const SALESFORCE_AUDIO_URL = (process.env.API_WEBHOOK_URL || 'http://api:8000/webhook/mensagem').replace('/webhook/mensagem', '/salesforce/audio')
const SALESFORCE_GROUP_JID = (process.env.SALESFORCE_GROUP_JID || '').trim()
const SALESFORCE_GRUPO_URL = (process.env.API_WEBHOOK_URL || 'http://api:8000/webhook/mensagem').replace('/webhook/mensagem', '/salesforce/grupo')
const idsProcessados = new Set()

// Grupo exclusivo do Salesforce (opt-in): só o grupo de SALESFORCE_GROUP_JID é encaminhado, e só ao módulo
// (nunca ao chatbot). Quem decide se o participante pode operar é a allowlist SALESFORCE_AUTHORIZED na API.
async function encaminharGrupoSalesforce(sock, msg, remoteJid) {
    try {
        const bruto = msg.message?.conversation || msg.message?.extendedTextMessage?.text || ''
        // Respostas do módulo começam com U+200B: são do bot e precisam ser ignoradas (evita loop).
        if (bruto.startsWith('\u200b')) return
        const texto = bruto.trim()
        if (!texto || !SALESFORCE_WEBHOOK_TOKEN) return
        if (!SALESFORCE_GROUP_JID) {
            if (/^!salesforce/i.test(texto)) console.log(`ℹ️ Salesforce: JID deste grupo = ${remoteJid} (coloque em SALESFORCE_GROUP_JID no Baileys)`)
            return
        }
        if (remoteJid !== SALESFORCE_GROUP_JID) return

        // O que o dono do número conectado digita chega como fromMe: o participante é a própria sessão.
        let participante = msg.key.fromMe
            ? String(sock.user?.id || '').replace(/:\d+@/, '@')
            : (msg.key.participantPn || msg.key.participant || '')
        if (participante.endsWith('@lid')) {
            try {
                const pn = await sock.signalRepository?.lidMapping?.getPNForLID?.(participante)
                if (pn && pn.endsWith('@s.whatsapp.net')) participante = pn
            } catch (e) {}
        }
        await axios.post(SALESFORCE_GRUPO_URL, {
            groupJid: remoteJid,
            participantJid: msg.key.fromMe ? participante : (msg.key.participant || ''),
            phoneJid: participante.endsWith('@s.whatsapp.net') ? participante : null,
            texto
        }, { headers: { 'X-Salesforce-Token': SALESFORCE_WEBHOOK_TOKEN }, timeout: 60000 })
        console.log(`📨 Salesforce (grupo) enviado | ${participante || 'participante desconhecido'}`)
    } catch (e) {
        console.error('Erro ao encaminhar mensagem do grupo Salesforce:', e.response?.status || e.message)
    }
}

async function transcreverAudio(buffer, mime, usuarioId) {
    const form = new FormData()
    form.append('file', new Blob([buffer], { type: mime }), 'audio.ogg')
    const resp = await fetch(`${AUDIO_URL}?usuario_id=${usuarioId}`, { method: 'POST', body: form })
    if (!resp.ok) throw new Error(`API respondeu ${resp.status}`)
    const data = await resp.json()
    if (!data.ok) console.error(`🔴 API de áudio recusou: erro=${data.erro || 'desconhecido'}`)
    return (data.texto || '').trim()
}

// O Charlie recebe o binário do áudio para transcrever no módulo charlie.py.
// O fluxo de transcrição do Prospector permanece separado e inalterado.
// Identifica respostas feitas pelo recurso nativo "Responder" do WhatsApp.
// Só tratamos como resposta ao Charlie quando o stanzaId aponta para uma
// mensagem enviada pela própria sessão (fromMe=true) e guardada pelo Baileys.
function getCharlieQuotedContext(msg) {
    const content = msg?.message || {}
    const candidates = [
        content.extendedTextMessage?.contextInfo,
        content.audioMessage?.contextInfo,
        content.imageMessage?.contextInfo,
        content.videoMessage?.contextInfo,
        content.documentMessage?.contextInfo,
        content.stickerMessage?.contextInfo,
        content.buttonsResponseMessage?.contextInfo,
        content.listResponseMessage?.contextInfo,
        content.templateButtonReplyMessage?.contextInfo,
    ]
    const contextInfo = candidates.find((item) => item?.stanzaId)
    const stanzaId = contextInfo?.stanzaId ? String(contextInfo.stanzaId) : null
    if (!stanzaId) return { quotedMessageId: null, quotedFromCharlie: false, quotedMessageText: '' }

    const original = msgStore.get(stanzaId)
    const quotedFromCharlie = Boolean(original?.key?.fromMe)
    const originalContent = original?.message || contextInfo?.quotedMessage || {}
    const quotedMessageText =
        originalContent.conversation
        || originalContent.extendedTextMessage?.text
        || originalContent.imageMessage?.caption
        || originalContent.videoMessage?.caption
        || originalContent.documentMessage?.caption
        || ''

    return {
        quotedMessageId: stanzaId,
        quotedFromCharlie,
        quotedMessageText: quotedFromCharlie ? String(quotedMessageText).slice(0, 2500) : '',
    }
}

async function encaminharAudioCharlie({ sock, msg, buffer, mime, remoteJid, pushName }) {
    if (!CHARLIE_WEBHOOK_URL || !CHARLIE_WEBHOOK_TOKEN) {
        console.error('❌ Charlie: webhook/token ausente; áudio não encaminhado.')
        return
    }

    const quoted = getCharlieQuotedContext(msg)
    const payload = {
        remoteJid,
        pushName,
        fromMe: false,
        messageId: msg.key?.id || null,
        ...quoted,
        audioBase64: buffer.toString('base64'),
        audioMime: (mime || 'audio/ogg').split(';')[0]
    }

    if (remoteJid.endsWith('@g.us')) {
        let participantJid = msg.key.participant
            || msg.key.participantPn
            || msg.key.remoteJidAlt
            || ''
        if (participantJid && participantJid.endsWith('@lid')) {
            try {
                const pn = await sock.signalRepository?.lidMapping?.getPNForLID?.(participantJid)
                if (pn && pn.endsWith('@s.whatsapp.net')) participantJid = pn
            } catch (e) {}
        }
        if (!participantJid) {
            console.log(`⚠️ Charlie: áudio em grupo sem participante identificado (${remoteJid}).`)
            return
        }
        try {
            const metadata = await sock.groupMetadata(remoteJid)
            if (!isConnectedAdmin(metadata, sock)) {
                console.log(`⛔ Charlie suspenso: número conectado não é admin em ${remoteJid}.`)
                return
            }
        } catch (e) {
            console.error('❌ Charlie: não foi possível validar administração do grupo:', e.message)
            return
        }
        payload.groupJid = remoteJid
        payload.participantJid = participantJid
    } else {
        let phoneJid = remoteJid.endsWith('@s.whatsapp.net') ? remoteJid : null
        if (remoteJid.endsWith('@lid')) {
            let viaRepo = null
            try {
                viaRepo = await sock.signalRepository?.lidMapping?.getPNForLID?.(remoteJid)
            } catch (e) {}
            const candidate = msg.key.remoteJidAlt || msg.key.senderPn || msg.key.participantPn || viaRepo || lidMap[remoteJid]
            if (candidate && candidate.endsWith('@s.whatsapp.net')) {
                phoneJid = candidate
                lidMap[remoteJid] = candidate
            }
        }
        if (!phoneJid) {
            console.log(`⚠️ Charlie: não foi possível resolver o telefone do áudio privado ${remoteJid}.`)
            return
        }
        payload.remoteJid = phoneJid
        payload.phoneJid = phoneJid
    }

    await axios.post(CHARLIE_WEBHOOK_URL, payload, {
        timeout: 120000,
        maxBodyLength: 50 * 1024 * 1024,
        headers: { 'X-Charlie-Token': CHARLIE_WEBHOOK_TOKEN }
    })
    console.log(`🎤 Áudio encaminhado ao Charlie para transcrição | ${payload.remoteJid}`)
}

let sockGlobal
let currentSock = null

// Apaga o conteúdo da sessão
function limparSessao() {
    try {
        for (const f of fs.readdirSync(AUTH_DIR)) {
            if (f === '.instance.lock') continue
            fs.rmSync(path.join(AUTH_DIR, f), { recursive: true, force: true })
        }
    } catch (e) {
        console.error('Erro ao limpar sessao:', e.message)
    }
}

// Apaga SÓ as sessões Signal
function limparSessoesCripto() {
    let n = 0
    try {
        for (const f of fs.readdirSync(AUTH_DIR)) {
            if (/^(session-|sender-key-|sender-key-memory-)/.test(f)) {
                fs.rmSync(path.join(AUTH_DIR, f), { force: true })
                n++
            }
        }
        console.log(`🧹 ${n} arquivo(s) de sessão Signal removidos (creds mantido).`)
    } catch (e) {
        console.error('Erro ao limpar sessões cripto:', e.message)
    }
    return n
}

// ── Reconexão controlada ──
let conectando = false
let timerReconexao = null
let tentativas = 0

function agendarReconexao(ms) {
    if (timerReconexao) return
    timerReconexao = setTimeout(() => {
        timerReconexao = null
        connectToWhatsApp()
    }, ms)
}

function reiniciarSocket(motivo) {
    console.log(`♻️ Reiniciando socket (${motivo})...`)
    const antigo = currentSock
    currentSock = null
    sockGlobal = null
    try { antigo?.end(undefined) } catch (e) {}
    agendarReconexao(1500)
}

let lastQR = null
const lidMap = {}

// =====================================================================
// ROTA QR CODE
// =====================================================================
app.get('/qrcode', async (req, res) => {
    if (!lastQR) {
        return res.send(`
            <html><body style="font-family:sans-serif;text-align:center;padding:40px">
                <h2>QR Code ainda não disponível</h2>
                <p>Aguarde alguns segundos e recarregue a página.</p>
                <script>setTimeout(()=>location.reload(), 3000)</script>
            </body></html>
        `)
    }

    try {
        const qrImageUrl = await QRCode.toDataURL(lastQR)
        res.send(`
            <html><body style="font-family:sans-serif;text-align:center;padding:40px;background:#f0f0f0">
                <h2>📱 Escaneie o QR Code no WhatsApp</h2>
                <img src="${qrImageUrl}" style="width:300px;height:300px;border:4px solid #25D366;border-radius:8px"/>
                <p>WhatsApp → Dispositivos Conectados → Conectar dispositivo</p>
                <p style="color:#999;font-size:12px">Esta página atualiza sozinha a cada 5s</p>
                <script>setTimeout(()=>location.reload(), 5000)</script>
            </body></html>
        `)
    } catch (e) {
        res.status(500).send('Erro ao gerar QR: ' + e.message)
    }
})

async function connectToWhatsApp() {
    if (conectando) return
    conectando = true

    try {
        await _conectar()
    } catch (e) {
        console.error('Falha ao conectar, tentando de novo em 10s:', e?.message || e)
        agendarReconexao(10000)
    } finally {
        conectando = false
    }
}

async function _conectar() {
    if (currentSock) {
        try { currentSock.end(undefined) } catch (e) {}
        currentSock = null
    }

    await aguardarLock()

    let version
    try {
        const r = await fetchLatestBaileysVersion()
        version = r.version
        console.log(`Versão do WhatsApp Web: v${version.join('.')}`)
    } catch (e) {
        console.error('Não foi possível buscar a versão do WhatsApp Web; usando a padrão do Baileys:', e.message)
    }

    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR)

    const sock = makeWASocket({
        ...(version ? { version } : {}),
        auth: state,
        logger: baileysLogger,
        printQRInTerminal: false,
        browser: ["Ubuntu", "Chrome", "122.0.0"],
        generateHighQualityLinkPreview: true,
        syncFullHistory: false,
        markOnlineOnConnect: false,
        keepAliveIntervalMs: 25000,
        connectTimeoutMs: 60000,
        defaultQueryTimeoutMs: 60000,
        getMessage: async (key) => msgStore.get(key.id)?.message || undefined,
        msgRetryCounterCache: retryCache
    })

    currentSock = sock

    const _enviar = sock.sendMessage.bind(sock)
    sock.sendMessage = async (...args) => {
        const r = await _enviar(...args)
        if (r?.key?.id) {
            msgStore.set(r.key.id, r)
            if (msgStore.size > 1000) msgStore.delete(msgStore.keys().next().value)
        }
        return r
    }

    sock.ev.on('connection.update', async (update) => {
        if (sock !== currentSock) return

        const { connection, lastDisconnect, qr } = update

        if (qr) {
            lastQR = qr
            console.log('\n👇 QR disponível em: http://localhost:3000/qrcode')
            qrcode.generate(qr, { small: true })

            try {
                const qrImageUrl = await QRCode.toDataURL(qr)
                io.emit('qr_code', { qr: qrImageUrl })
                await salvarQRnoRedis(qrImageUrl)
            } catch(e) {}
        }

        if (connection === 'close') {
            lastQR = null
            sockGlobal = null
            limparQRnoRedis()

            const codigo = (lastDisconnect?.error instanceof Boom)
                ? lastDisconnect.error.output?.statusCode
                : undefined

            console.log(`Conexão fechada (código ${codigo ?? 'desconhecido'}).`)

            if (codigo === DisconnectReason.loggedOut) {
                console.log('Sessao encerrada pelo celular. Limpando sessao e gerando novo QR...')
                limparSessao()
                tentativas = 0
                agendarReconexao(1000)
                return
            }

            if (codigo === DisconnectReason.badSession) {
                console.log('Sessão inválida (badSession). Limpando sessões Signal...')
                limparSessoesCripto()
            }

            let espera = Math.min(30000, 2000 * Math.pow(2, tentativas++))

            if (codigo === DisconnectReason.connectionReplaced) {
                console.log('⚠️ Conexão substituída: OUTRA instância/dispositivo está usando esta sessão. Aguardando 30s.')
                espera = 30000
            }

            console.log(`Reconectando em ${Math.round(espera / 1000)}s...`)
            agendarReconexao(espera)

        } else if (connection === 'open') {
            lastQR = null
            limparQRnoRedis()
            tentativas = 0
            console.log('✅ WHATSAPP CONECTADO - AGUARDANDO COMANDOS')
            sockGlobal = sock
            io.emit('wpp_conectado', { status: true })
        }
    })

    sock.ev.on('creds.update', saveCreds)

    // Constrói mapa LID → número real
    sock.ev.on('contacts.upsert', (contacts) => {
        for (const c of contacts) {
            if (c.lid && c.id) {
                lidMap[c.lid] = c.id
            }
            if (c.id && c.id.endsWith('@lid') && c.notify) {
                lidMap[c.id] = c.id
            }
        }
    })

    sock.ev.on('chats.phoneNumberShare', ({ lid, jid }) => {
        if (lid && jid) {
            lidMap[lid] = jid
            console.log(`🔗 LID mapeado (phoneNumberShare): ${lid} → ${jid}`)
        }
    })

    sock.ev.on('contacts.update', (updates) => {
        for (const c of updates) {
            if (c.lid && c.id) {
                lidMap[c.lid] = c.id
            }
        }
    })

    // Processa mensagens recentes da fila offline
    const JANELA_APPEND_MS = 10 * 60 * 1000

    const tsMs = (t) => {
        const n = (t && typeof t === 'object' && typeof t.toNumber === 'function')
            ? t.toNumber()
            : Number(t)
        return n ? n * 1000 : 0
    }

    sock.ev.on('messages.upsert', async ({ messages, type }) => {
        if (sock !== currentSock) return

        for (const m of messages) {
            try {
                if (type !== 'notify') {
                    const idade = Date.now() - tsMs(m.messageTimestamp)

                    if (!m.message || m.key?.fromMe || !tsMs(m.messageTimestamp) || idade > JANELA_APPEND_MS) continue

                    console.log(`📬 Mensagem da fila offline (type=${type}, ${Math.round(idade / 1000)}s atrás) — processando`)
                }

                await processarMensagem(m)

            } catch (e) {
                console.error('Erro ao processar mensagem:', e?.message || e)
            }
        }
    })

    async function processarMensagem(msg) {
        if (!msg?.key?.remoteJid) return

        if (!msg.message) {
            console.log(`⚠️ Mensagem sem conteúdo (falha ao descriptografar) id=${msg.key.id} de ${msg.key.remoteJid}`)
            return
        }

        msg = { ...msg, message: normalizeMessageContent(msg.message) || msg.message }

        const idUnico = msg.key.id

        if (idUnico) {
            // Guarda mensagens recebidas para permitir respostas citadas no WhatsApp.
            msgStore.set(idUnico, msg)
            if (msgStore.size > 1000) {
                msgStore.delete(msgStore.keys().next().value)
            }

            if (idsProcessados.has(idUnico)) return
            idsProcessados.add(idUnico)
            if (idsProcessados.size > 2000) idsProcessados.delete(idsProcessados.values().next().value)
        }

        const remoteJid = msg.key.remoteJid

        console.log(`📥 Mensagem recebida: tipo=${Object.keys(msg.message)[0]} de=${remoteJid} fromMe=${!!msg.key.fromMe}`)

        const isGroup = remoteJid.endsWith('@g.us')

        // Prospector continua somente no privado.
        // Charlie agora recebe mensagens de grupos e conversas privadas.
        if (WHATSAPP_ROLE === 'prospector' && isGroup) {
            await encaminharGrupoSalesforce(sock, msg, remoteJid)
            return
        }

        const pushName = msg.pushName || ''
        const fromMe = msg.key.fromMe || false

        const text = msg.message?.conversation
            || msg.message?.extendedTextMessage?.text
            || null
        const quotedContext = getCharlieQuotedContext(msg)

        const imageMsg = msg.message?.imageMessage
        const videoMsg = msg.message?.videoMessage
        const audioMsg = msg.message?.audioMessage
        const stickerMsg = msg.message?.stickerMessage

        if (text) {
            io.emit('nova_mensagem', { remoteJid, pushName, text, fromMe })

        } else if (imageMsg) {
            try {
                const buffer = await downloadMediaMessage(msg, 'buffer', {}, {
                    logger: pino({ level: 'silent' }),
                    reuploadRequest: sock.updateMediaMessage
                })

                const base64 = buffer.toString('base64')
                const mime = imageMsg.mimetype || 'image/jpeg'

                io.emit('nova_mensagem', {
                    remoteJid,
                    pushName,
                    fromMe,
                    mediaType: 'image',
                    mediaBase64: `data:${mime};base64,${base64}`,
                    caption: imageMsg.caption || ''
                })

            } catch(e) {
                io.emit('nova_mensagem', {
                    remoteJid,
                    pushName,
                    fromMe,
                    text: '📷 Imagem (erro ao baixar)'
                })
            }

        } else if (videoMsg) {
            try {
                const buffer = await downloadMediaMessage(msg, 'buffer', {}, {
                    logger: pino({ level: 'silent' }),
                    reuploadRequest: sock.updateMediaMessage
                })

                const base64 = buffer.toString('base64')
                const mime = videoMsg.mimetype || 'video/mp4'

                io.emit('nova_mensagem', {
                    remoteJid,
                    pushName,
                    fromMe,
                    mediaType: 'video',
                    mediaBase64: `data:${mime};base64,${base64}`,
                    caption: videoMsg.caption || ''
                })

            } catch(e) {
                io.emit('nova_mensagem', {
                    remoteJid,
                    pushName,
                    fromMe,
                    text: '🎥 Vídeo (erro ao baixar)'
                })
            }

        } else if (audioMsg) {
            try {
                console.log(`🎤 Áudio recebido (${audioMsg.seconds || '?'}s) de ${remoteJid} — baixando...`)

                const buffer = await downloadMediaMessage(msg, 'buffer', {}, {
                    logger: pino({ level: 'silent' }),
                    reuploadRequest: sock.updateMediaMessage
                })

                console.log(`🎤 Áudio baixado: ${buffer.length} bytes`)

                const base64 = buffer.toString('base64')
                const mime = audioMsg.mimetype || 'audio/ogg; codecs=opus'

                io.emit('nova_mensagem', {
                    remoteJid,
                    pushName,
                    fromMe,
                    mediaType: 'audio',
                    mediaBase64: `data:${mime};base64,${base64}`
                })

                // Charlie: encaminha o áudio original para transcrição pedagógica.
                if (WHATSAPP_ROLE === 'charlie' && !fromMe) {
                    try {
                        await encaminharAudioCharlie({ sock, msg, buffer, mime, remoteJid, pushName })
                    } catch (e) {
                        console.error('❌ Charlie: falha ao encaminhar áudio:', e.response?.data || e.message)
                    }
                }

                // Transcrição automática: somente Prospector, privado.
                if (WHATSAPP_ROLE === 'prospector' && !remoteJid.endsWith('@g.us') && TRANSCREVER_AUDIOS && !fromMe && !audiosJaTratados.has(msg.key.id)) {
                    audiosJaTratados.add(msg.key.id)

                    if (audiosJaTratados.size > 500) {
                        audiosJaTratados.delete(audiosJaTratados.values().next().value)
                    }

                    ;(async () => {
                        try {
                            const usuarioId = parseInt(process.env.USUARIO_ID || '1')

                            await sock.sendPresenceUpdate('composing', remoteJid)

                            console.log(`🎙️ Enviando áudio para transcrição: ${AUDIO_URL}`)

                            const texto = await transcreverAudio(buffer, mime.split(';')[0], usuarioId)

                            await sock.sendPresenceUpdate('paused', remoteJid)

                            if (!texto) {
                                console.log(`🎙️ Áudio sem fala reconhecida (${remoteJid})`)
                                return
                            }

                            // Salesforce (opt-in): se o módulo assumir o áudio, não envia o eco da transcrição.
                            // Falha ou resposta negativa = comportamento de sempre.
                            if (SALESFORCE_AUDIO) {
                                try {
                                    const sf = await axios.post(SALESFORCE_AUDIO_URL, {
                                        usuario_id: usuarioId,
                                        remoteJid,
                                        phoneJid: msg.key.remoteJidAlt || msg.key.senderPn || null,
                                        texto
                                    }, { timeout: 90000, headers: { 'X-Salesforce-Token': SALESFORCE_WEBHOOK_TOKEN } })
                                    if (sf.data?.tratado) {
                                        console.log(`🧾 Áudio tratado pelo módulo Salesforce (${remoteJid})`)
                                        return
                                    }
                                } catch (e) {
                                    console.error('⚠️ Módulo Salesforce indisponível para áudio, seguindo fluxo normal:', e.response?.status || e.message)
                                }
                            }

                            const resposta = `${TRANSCRICAO_CABECALHO}\n\n${texto}`

                            await sock.sendMessage(remoteJid, { text: resposta })

                            io.emit('nova_mensagem', {
                                remoteJid,
                                text: resposta,
                                fromMe: true
                            })

                            console.log(`🎙️ Transcrição enviada para ${remoteJid} (${texto.length} caracteres)`)

                        } catch (e) {
                            console.error(`❌ Erro ao transcrever áudio (${AUDIO_URL}):`, e.message)
                        }
                    })()
                }

            } catch(e) {
                console.error(`❌ ERRO ao baixar/decifrar áudio de ${remoteJid}:`, e?.message || e)
                registrarFalhaDecrypt('download-audio')
                io.emit('nova_mensagem', {
                    remoteJid,
                    pushName,
                    fromMe,
                    text: '🎵 Áudio (erro ao baixar)'
                })
            }

        } else if (stickerMsg) {
            io.emit('nova_mensagem', {
                remoteJid,
                pushName,
                fromMe,
                text: '🎨 Sticker'
            })
        }

        if (!fromMe && text) {
            const usuarioId = parseInt(process.env.USUARIO_ID || '1')

            if (WHATSAPP_ROLE === 'charlie') {

                if (!CHARLIE_WEBHOOK_URL || !CHARLIE_WEBHOOK_TOKEN) {
                    console.error('❌ Instância Charlie sem CHARLIE_WEBHOOK_URL/TOKEN.')

                } else if (isGroup) {

                    // Charlie em grupos: mantém a validação de administrador.
                    const groupJid = remoteJid

                    let participantJid = msg.key.participant
                        || msg.key.participantPn
                        || msg.key.remoteJidAlt
                        || ''

                    if (participantJid && participantJid.endsWith('@lid')) {
                        try {
                            const pn = await sock.signalRepository?.lidMapping?.getPNForLID?.(participantJid)
                            if (pn && pn.endsWith('@s.whatsapp.net')) participantJid = pn
                        } catch (e) {}
                    }

                    if (!participantJid) {
                        console.log(`⚠️ Charlie: participante não identificado no grupo ${groupJid}; ignorando.`)

                    } else {
                        try {
                            const metadata = await sock.groupMetadata(groupJid)

                            if (!isConnectedAdmin(metadata, sock)) {
                                console.log(`⛔ Charlie suspenso: número conectado não é admin em ${groupJid}.`)

                            } else {
                                await axios.post(CHARLIE_WEBHOOK_URL, {
                                    remoteJid: groupJid,
                                    groupJid,
                                    participantJid,
                                    pushName,
                                    text,
                                    fromMe: false,
                                    messageId: msg.key.id || null,
                                    ...quotedContext
                                }, {
                                    timeout: 20000,
                                    headers: { 'X-Charlie-Token': CHARLIE_WEBHOOK_TOKEN }
                                })

                                console.log(`📚 Mensagem de grupo encaminhada ao Charlie | grupo=${groupJid} | aluno=${participantJid}`)
                            }

                        } catch (e) {
                            console.error('❌ Falha no encaminhamento de grupo Charlie:', e.response?.status || e.message)
                        }
                    }

                } else {

                    // Charlie no privado: encaminha as respostas dos alunos.
                    let phoneJid = remoteJid.endsWith('@s.whatsapp.net')
                        ? remoteJid
                        : null

                    if (remoteJid.endsWith('@lid')) {
                        let viaRepo = null

                        try {
                            viaRepo = await sock.signalRepository?.lidMapping?.getPNForLID?.(remoteJid)
                        } catch (e) {}

                        const candidato =
                            msg.key.remoteJidAlt ||
                            msg.key.senderPn ||
                            msg.key.participantPn ||
                            viaRepo ||
                            lidMap[remoteJid]

                        if (candidato && candidato.endsWith('@s.whatsapp.net')) {
                            phoneJid = candidato
                            lidMap[remoteJid] = candidato

                            console.log(`🔄 Charlie: LID privado resolvido: ${remoteJid} → ${phoneJid}`)
                        }
                    }

                    if (!phoneJid) {
                        console.log(`⚠️ Charlie: não foi possível resolver o telefone do privado ${remoteJid}; mensagem ignorada para evitar perfil LID.`)

                    } else {
                        try {
                            await axios.post(CHARLIE_WEBHOOK_URL, {
                                remoteJid: phoneJid,
                                phoneJid,
                                pushName,
                                text,
                                fromMe: false,
                                messageId: msg.key.id || null,
                                ...quotedContext
                            }, {
                                timeout: 20000,
                                headers: { 'X-Charlie-Token': CHARLIE_WEBHOOK_TOKEN }
                            })

                            console.log(`📩 Mensagem privada encaminhada ao Charlie | aluno=${phoneJid}`)

                        } catch (e) {
                            console.error('❌ Falha no encaminhamento privado Charlie:', e.response?.status || e.message)
                        }
                    }
                }

            } else {

                // Instância Prospector: preserva o fluxo privado original.
                let phoneJid = null
                const ehLid = remoteJid.endsWith('@lid')

                try {
                    if (ehLid) {
                        let viaRepo = null

                        try {
                            viaRepo = await sock.signalRepository?.lidMapping?.getPNForLID?.(remoteJid)
                        } catch (e) {}

                        const candidato =
                            msg.key.remoteJidAlt ||
                            msg.key.senderPn ||
                            msg.key.participantPn ||
                            viaRepo ||
                            lidMap[remoteJid]

                        if (candidato && candidato.endsWith('@s.whatsapp.net')) {
                            phoneJid = candidato
                            lidMap[remoteJid] = candidato
                            console.log(`🔄 LID resolvido: ${remoteJid} → ${phoneJid}`)
                        }
                    }

                    await axios.post(process.env.API_WEBHOOK_URL || 'http://api:8000/webhook/mensagem', {
                        usuario_id: usuarioId,
                        remoteJid,
                        lid: ehLid ? remoteJid : null,
                        phoneJid,
                        pushName,
                        text,
                        fromMe
                    }, SALESFORCE_WEBHOOK_TOKEN ? { headers: { 'X-Salesforce-Token': SALESFORCE_WEBHOOK_TOKEN } } : undefined)

                    console.log(`📨 Webhook Prospector enviado (usuario_id=${usuarioId}) | ${phoneJid || remoteJid}`)

                } catch (e) {
                    console.error('Erro ao encaminhar mensagem ao Prospector:', e.response?.status || e.message)
                }
            }

            // Typebot: somente Prospector.
            if (WHATSAPP_ROLE === 'prospector' && TYPEBOT_URL && process.env.USAR_TYPEBOT === 'true') {
                try {
                    const { data } = await axios.post(TYPEBOT_URL, { message: text, remoteJid })

                    if (data.messages && data.messages.length > 0) {
                        for (const message of data.messages) {
                            await sock.sendPresenceUpdate('composing', remoteJid)
                            await new Promise(r => setTimeout(r, 800))

                            if (message.type === 'text') {
                                const responseText = message.content.richText
                                    .map(n => n.children.map(c => c.text).join(''))
                                    .join('\n')

                                await sock.sendMessage(remoteJid, { text: responseText })

                                io.emit('nova_mensagem', {
                                    remoteJid,
                                    text: responseText,
                                    fromMe: true
                                })

                            } else if (message.type === 'image') {
                                await sock.sendMessage(remoteJid, { image: { url: message.content.url } })

                                io.emit('nova_mensagem', {
                                    remoteJid,
                                    text: 'Imagem enviada',
                                    fromMe: true
                                })

                            } else if (message.type === 'audio') {
                                await sock.sendMessage(remoteJid, {
                                    audio: { url: message.content.url },
                                    mimetype: 'audio/mp4',
                                    ptt: true
                                })

                                io.emit('nova_mensagem', {
                                    remoteJid,
                                    text: 'Áudio enviado',
                                    fromMe: true
                                })
                            }
                        }
                    }

                } catch (error) {
                    console.error('❌ ERRO NA INTEGRAÇÃO COM TYPEBOT:', error.response?.data || error.message)
                }
            }
        }
    }
}

// ── WebSocket ──
io.on('connection', (socket) => {
    console.log('Interface web conectada no WebSocket')

    if (lastQR) {
        QRCode.toDataURL(lastQR)
            .then(url => socket.emit('qr_code', { qr: url }))
            .catch(() => {})
    }

    socket.on('enviar_resposta', async (data) => {
        if (!sockGlobal || !data.jid) return

        try {
            if (data.mediaBase64) {
                const matches = data.mediaBase64.match(/^data:([^;]+);base64,(.+)$/)
                if (!matches) return

                const mime = matches[1]
                const buffer = Buffer.from(matches[2], 'base64')
                const caption = data.caption || ''

                if (data.mediaType === 'video') {
                    await sockGlobal.sendMessage(data.jid, {
                        video: buffer,
                        caption,
                        mimetype: mime
                    })
                } else {
                    await sockGlobal.sendMessage(data.jid, {
                        image: buffer,
                        caption,
                        mimetype: mime
                    })
                }

                io.emit('nova_mensagem', {
                    remoteJid: data.jid,
                    fromMe: true,
                    mediaType: data.mediaType,
                    mediaBase64: data.mediaBase64,
                    caption
                })

            } else if (data.text) {
                await sockGlobal.sendMessage(data.jid, { text: data.text })

                io.emit('nova_mensagem', {
                    remoteJid: data.jid,
                    text: data.text,
                    fromMe: true
                })
            }

        } catch (err) {
            console.error('Erro ao responder via painel:', err)
        }
    })
})

// ── Lista grupos em que Charlie é administrador ──
app.get('/groups', async (req, res) => {
    if (WHATSAPP_ROLE !== 'charlie') {
        return res.status(403).json({
            error: 'Endpoint disponível apenas na instância Charlie.'
        })
    }

    if (!sockGlobal?.user) {
        return res.status(503).json({ connected: false, groups: [] })
    }

    try {
        const groups = await sockGlobal.groupFetchAllParticipating()
        const result = []

        for (const [id, group] of Object.entries(groups || {})) {
            let metadata = group

            try {
                metadata = await sockGlobal.groupMetadata(id)
            } catch (e) {}

            if (isConnectedAdmin(metadata, sockGlobal)) {
                result.push({
                    id,
                    subject: metadata.subject || group.subject || id,
                    size: metadata.participants?.length || 0,
                    isAdmin: true
                })
            }
        }

        res.json({ connected: true, groups: result })

    } catch (e) {
        console.error('Falha ao listar grupos:', e.message)
        res.status(500).json({
            connected: true,
            groups: [],
            error: e.message
        })
    }
})

app.get('/qrcode-json', async (req, res) => {
    if (!lastQR) return res.json({ qr: null })

    try {
        const qrImageUrl = await QRCode.toDataURL(lastQR)
        res.json({ qr: qrImageUrl })
    } catch(e) {
        res.json({ qr: null })
    }
})

// Desconecta o número atual, apaga a sessão e gera um QR novo.
app.post('/logout', async (req, res) => {
    try {
        const antigo = currentSock

        currentSock = null
        sockGlobal = null
        lastQR = null

        await limparQRnoRedis()

        if (antigo) {
            try { await antigo.logout() } catch (e) {}
            try { antigo.end(undefined) } catch (e) {}
        }

        limparSessao()
        setTimeout(connectToWhatsApp, 1000)

        res.json({ ok: true })

    } catch (e) {
        res.status(500).json({ ok: false, error: e.message })
    }
})

app.get('/status', (req, res) => {
    if (sockGlobal && sockGlobal.user) {
        res.json({
            connected: true,
            number: sockGlobal.user.id.split(':')[0],
            role: WHATSAPP_ROLE,
            problemaSessao
        })
    } else {
        res.json({
            connected: false,
            number: "",
            role: WHATSAPP_ROLE,
            qrPending: !!lastQR,
            problemaSessao
        })
    }
})

// Diagnóstico da criptografia
app.get('/diagnostico', (req, res) => {
    let arquivos = []

    try {
        arquivos = fs.readdirSync(AUTH_DIR)
    } catch (e) {}

    res.json({
        host: HOST,
        conectado: !!(sockGlobal && sockGlobal.user),
        falhasRecentes: falhasDecrypt.length,
        curasUltimos30min: curasFeitas.length,
        problemaSessao,
        sessoesSignal: arquivos.filter(f => /^(session-|sender-key-)/.test(f)).length,
        lock: lerLock()
    })
})

// Limpa as sessões Signal manualmente e reinicia o socket.
app.post('/reset-sessoes', (req, res) => {
    const n = limparSessoesCripto()

    problemaSessao = false
    curasFeitas = []

    reiniciarSocket('reset manual')

    res.json({ ok: true, removidos: n })
})

app.post('/disparar', async (req, res) => {
    try {
        const { number, message, image, videoUrl } = req.body

        if (!sockGlobal) {
            return res.status(503).json({ error: "WhatsApp não conectado." })
        }

        if (!number || !message) {
            return res.status(400).json({ error: "Número e mensagem são obrigatórios." })
        }

        const jid = number.includes('@')
            ? number
            : `${number}@s.whatsapp.net`

        await sockGlobal.sendPresenceUpdate('composing', jid)
        await new Promise(r => setTimeout(r, 1500))

        if (videoUrl) {
            await sockGlobal.sendMessage(jid, {
                video: { url: videoUrl },
                caption: message
            })

        } else if (image) {
            await sockGlobal.sendMessage(jid, {
                image: Buffer.from(image, 'base64'),
                caption: message
            })

        } else {
            await sockGlobal.sendMessage(jid, { text: message })
        }

        io.emit('nova_mensagem', {
            remoteJid: jid,
            text: message,
            fromMe: true
        })

        console.log(`🚀 Mensagem enviada via API para: ${number}`)

        res.status(200).json({
            status: "success",
            message: "Disparo efetuado"
        })

    } catch (error) {
        console.error("Falha no disparo via API:", error)
        res.status(500).json({ error: error.message })
    }
})

app.post('/ia-responder', async (req, res) => {
    try {
        const { number, message, quotedMessageId, audioBase64, audioMime } = req.body

        if (!sockGlobal) {
            return res.status(503).json({ error: "WhatsApp não conectado." })
        }

        if (!number || !message) {
            return res.status(400).json({ error: "number e message são obrigatórios." })
        }

        const jid = number.includes('@')
            ? number
            : `${number}@s.whatsapp.net`

        await sockGlobal.sendPresenceUpdate('composing', jid)
        await new Promise(r => setTimeout(r, 1200))

        const storedQuotedMessage = quotedMessageId
            ? msgStore.get(String(quotedMessageId))
            : null

        // Em conversas privadas com LID, a resposta pode sair pelo PN resolvido.
        // Ajusta o remoteJid da citação para o destino efetivo quando necessário.
        const quotedMessage = storedQuotedMessage
            ? {
                ...storedQuotedMessage,
                key: { ...storedQuotedMessage.key, remoteJid: jid }
            }
            : null

        await sockGlobal.sendMessage(
            jid,
            { text: message },
            quotedMessage ? { quoted: quotedMessage } : undefined
        )

        io.emit('nova_mensagem', {
            remoteJid: jid,
            text: message,
            fromMe: true
        })

        let audioSent = false
        if (audioBase64) {
            try {
                const audioBuffer = Buffer.from(String(audioBase64), 'base64')
                if (!audioBuffer.length || audioBuffer.length > 24 * 1024 * 1024) {
                    throw new Error('Áudio vazio ou maior que 24 MB.')
                }
                await sockGlobal.sendMessage(jid, {
                    audio: audioBuffer,
                    mimetype: audioMime || 'audio/mpeg',
                    ptt: false
                })
                audioSent = true
                io.emit('nova_mensagem', {
                    remoteJid: jid,
                    text: '🔊 Charlie enviou uma resposta em áudio.',
                    fromMe: true,
                    mediaType: 'audio'
                })
            } catch (audioError) {
                // A mensagem escrita já foi entregue; falha no áudio não deve desfazer a resposta.
                console.error('⚠️ Falha ao enviar áudio do Charlie:', audioError.message)
            }
        }

        console.log(`🤖 IA respondeu para: ${number}${audioSent ? ' (com áudio)' : ''}`)

        res.status(200).json({ status: "success", audioSent })

    } catch (error) {
        console.error("Erro no /ia-responder:", error)
        res.status(500).json({ error: error.message })
    }
})

const PORT = process.env.PORT || 3000

httpServer.listen(PORT, () => {
    console.log(`🚀 SERVIDOR RODANDO NA PORTA ${PORT}`)
    console.log('📱 QR Code disponível em: /qrcode')
    connectToWhatsApp()
})
