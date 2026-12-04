import { makeWASocket, useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion, downloadMediaMessage } from '@whiskeysockets/baileys'
import { Boom } from '@hapi/boom'
import axios from 'axios'
import qrcode from 'qrcode-terminal'
import QRCode from 'qrcode'           // ← NOVO: gera QR como imagem
import pino from 'pino'
import express from 'express'
import cors from 'cors'
import { createServer } from 'http'
import { Server } from 'socket.io'
import { createClient } from 'redis'
import fs from 'fs'
import path from 'path'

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

const httpServer = createServer(app)
const io = new Server(httpServer, { 
    cors: { origin: '*', methods: ["GET", "POST"] } 
})

// ── REDIS ──────────────────────────────────────────────────────────
const redisClient = createClient({ url: process.env.REDIS_URL || 'redis://redis:6379' })
redisClient.connect().catch(e => console.error('Redis connect error:', e))

async function salvarQRnoRedis(qrBase64) {
    try { await redisClient.set('baileys:qr', qrBase64, { EX: 60 }) } catch(e) {}
}
async function limparQRnoRedis() {
    try { await redisClient.del('baileys:qr') } catch(e) {}
}

const TYPEBOT_URL = process.env.TYPEBOT_URL

// ── Transcrição de áudio (NOVO) ───────────────────────────────────────────────
// Liga/desliga com TRANSCREVER_AUDIOS=0 (padrão: ligado).
// Quando alguém envia áudio no privado, a API transcreve (Groq Whisper) e a
// transcrição é enviada de volta na mesma conversa.
const TRANSCREVER_AUDIOS = process.env.TRANSCREVER_AUDIOS !== '0'
const TRANSCRICAO_CABECALHO = process.env.TRANSCRICAO_CABECALHO || '🤖 *TRANSCRIÇÃO IA* — seu áudio, por escrito:'
const AUDIO_URL = (process.env.API_WEBHOOK_URL || 'http://api:8000/webhook/mensagem').replace('/webhook/mensagem', '/webhook/audio')
const audiosJaTratados = new Set()

async function transcreverAudio(buffer, mime, usuarioId) {
    const form = new FormData()
    form.append('file', new Blob([buffer], { type: mime }), 'audio.ogg')
    const resp = await fetch(`${AUDIO_URL}?usuario_id=${usuarioId}`, { method: 'POST', body: form })
    if (!resp.ok) throw new Error(`API respondeu ${resp.status}`)
    const data = await resp.json()
    return (data.texto || '').trim()
}
let sockGlobal
let currentSock = null   // socket ativo; sockets antigos sao ignorados (evita reconexao duplicada)
const AUTH_DIR = 'auth_info_final'

// Apaga o conteudo da sessao (a pasta e um volume, entao nao removemos a pasta em si)
function limparSessao() {
    try {
        for (const f of fs.readdirSync(AUTH_DIR)) {
            fs.rmSync(path.join(AUTH_DIR, f), { recursive: true, force: true })
        }
    } catch (e) { console.error('Erro ao limpar sessao:', e.message) }
}
let lastQR = null   // ← guarda o último QR gerado
const lidMap = {}   // mapa LID → JID real (ex: "123...@lid" → "5511...@s.whatsapp.net")

// =====================================================================
// ROTA QR CODE — acesse no navegador: http://SEU_IP:3001/qrcode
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
    const { version, isLatest } = await fetchLatestBaileysVersion()
    console.log(`Versão do WhatsApp Web: v${version.join('.')}`)

    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR)
    
    const sock = makeWASocket({
        version,
        auth: state,
        logger: pino({ level: process.env.BAILEYS_LOG_LEVEL || 'warn' }),   // warn mostra erros de decriptação/sessão
        printQRInTerminal: false,
        browser: ["Ubuntu", "Chrome", "122.0.0"],   // ← versão corrigida
        generateHighQualityLinkPreview: true,
        syncFullHistory: false,
        // Sem isto, o reenvio (retry) pedido pelo destinatário falha e a mensagem
        // fica como "Aguardando mensagem" no celular dele e no seu.
        getMessage: async (key) => msgStore.get(key.id)?.message || undefined,
        msgRetryCounterCache: retryCache
    })
    currentSock = sock

    // Guarda o que enviamos para poder reenviar quando o destinatário pedir retry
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
        if (sock !== currentSock) return   // socket antigo (apos logout/troca de numero)
        const { connection, lastDisconnect, qr } = update
        
        if (qr) {
            lastQR = qr  // ← salva para a rota /qrcode
            console.log('\n👇 QR disponível em: http://localhost:3000/qrcode')
            qrcode.generate(qr, { small: true })
            try {
                const qrImageUrl = await QRCode.toDataURL(qr)
                io.emit('qr_code', { qr: qrImageUrl })
                await salvarQRnoRedis(qrImageUrl)  // ← salva no Redis
            } catch(e) {}
        }

        if (connection === 'close') {
            lastQR = null
            sockGlobal = null
            limparQRnoRedis()
            const codigo = (lastDisconnect?.error instanceof Boom) ? lastDisconnect.error.output?.statusCode : undefined
            if (codigo === DisconnectReason.loggedOut) {
                console.log('Sessao encerrada pelo celular. Limpando sessao e gerando novo QR...')
                limparSessao()
                setTimeout(connectToWhatsApp, 1000)
                return
            }
            const shouldReconnect = (lastDisconnect?.error instanceof Boom)
                ? lastDisconnect.error.output?.statusCode !== DisconnectReason.loggedOut
                : true
            console.log('Conexão fechada. Tentando reconectar:', shouldReconnect)
            if (shouldReconnect) connectToWhatsApp()
        } else if (connection === 'open') {
            lastQR = null
            limparQRnoRedis()
            console.log('✅ WHATSAPP CONECTADO - AGUARDANDO COMANDOS')
            sockGlobal = sock
            io.emit('wpp_conectado', { status: true })
        }
    })

    sock.ev.on('creds.update', saveCreds)

    // Constrói mapa LID → número real para resolver @lid nas mensagens recebidas
    sock.ev.on('contacts.upsert', (contacts) => {
        for (const c of contacts) {
            if (c.lid && c.id) {
                lidMap[c.lid] = c.id
            }
            // também indexa o próprio JID caso venha como lid no futuro
            if (c.id && c.id.endsWith('@lid') && c.notify) {
                lidMap[c.id] = c.id
            }
        }
    })

    // Evento oficial: o contato compartilhou o número (LID → telefone)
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

    sock.ev.on('messages.upsert', async ({ messages, type }) => {
        if (type !== 'notify') return
        const msg = messages[0]

        const remoteJid = msg.key.remoteJid

        // Ignora grupos (@g.us) — responde APENAS no privado
        if (remoteJid.endsWith('@g.us')) return

        const pushName  = msg.pushName || ''
        const fromMe    = msg.key.fromMe || false

        const text      = msg.message?.conversation
                       || msg.message?.extendedTextMessage?.text
                       || null

        const imageMsg   = msg.message?.imageMessage
        const videoMsg   = msg.message?.videoMessage
        const audioMsg   = msg.message?.audioMessage
        const stickerMsg = msg.message?.stickerMessage

        if (text) {
            io.emit('nova_mensagem', { remoteJid, pushName, text, fromMe })
        } else if (imageMsg) {
            try {
                const buffer = await downloadMediaMessage(msg, 'buffer', {}, { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage })
                const base64 = buffer.toString('base64')
                const mime   = imageMsg.mimetype || 'image/jpeg'
                io.emit('nova_mensagem', { remoteJid, pushName, fromMe, mediaType: 'image', mediaBase64: `data:${mime};base64,${base64}`, caption: imageMsg.caption || '' })
            } catch(e) {
                io.emit('nova_mensagem', { remoteJid, pushName, fromMe, text: '📷 Imagem (erro ao baixar)' })
            }
        } else if (videoMsg) {
            try {
                const buffer = await downloadMediaMessage(msg, 'buffer', {}, { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage })
                const base64 = buffer.toString('base64')
                const mime   = videoMsg.mimetype || 'video/mp4'
                io.emit('nova_mensagem', { remoteJid, pushName, fromMe, mediaType: 'video', mediaBase64: `data:${mime};base64,${base64}`, caption: videoMsg.caption || '' })
            } catch(e) {
                io.emit('nova_mensagem', { remoteJid, pushName, fromMe, text: '🎥 Vídeo (erro ao baixar)' })
            }
        } else if (audioMsg) {
            try {
                const buffer = await downloadMediaMessage(msg, 'buffer', {}, { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage })
                const base64 = buffer.toString('base64')
                const mime   = audioMsg.mimetype || 'audio/ogg; codecs=opus'
                io.emit('nova_mensagem', { remoteJid, pushName, fromMe, mediaType: 'audio', mediaBase64: `data:${mime};base64,${base64}` })

                // ── Transcrição automática (só áudios RECEBIDOS, só no privado) ──
                if (TRANSCREVER_AUDIOS && !fromMe && !audiosJaTratados.has(msg.key.id)) {
                    audiosJaTratados.add(msg.key.id)
                    if (audiosJaTratados.size > 500) audiosJaTratados.delete(audiosJaTratados.values().next().value)
                    // roda em segundo plano para não travar o resto do fluxo
                    ;(async () => {
                        try {
                            const usuarioId = parseInt(process.env.USUARIO_ID || '1')
                            await sock.sendPresenceUpdate('composing', remoteJid)
                            const texto = await transcreverAudio(buffer, mime.split(';')[0], usuarioId)
                            await sock.sendPresenceUpdate('paused', remoteJid)
                            if (!texto) { console.log(`🎙️ Áudio sem fala reconhecida (${remoteJid})`); return }
                            const resposta = `${TRANSCRICAO_CABECALHO}\n\n${texto}`
                            await sock.sendMessage(remoteJid, { text: resposta })
                            io.emit('nova_mensagem', { remoteJid, text: resposta, fromMe: true })
                            console.log(`🎙️ Transcrição enviada para ${remoteJid} (${texto.length} caracteres)`)
                        } catch (e) {
                            // falha silenciosa: nunca manda erro para o cliente
                            console.error('Erro ao transcrever áudio:', e.message)
                        }
                    })()
                }
            } catch(e) {
                io.emit('nova_mensagem', { remoteJid, pushName, fromMe, text: '🎵 Áudio (erro ao baixar)' })
            }
        } else if (stickerMsg) {
            io.emit('nova_mensagem', { remoteJid, pushName, fromMe, text: '🎨 Sticker' })
        }

        if (!fromMe && text) {
            // ── Envia para a IA do Prospector ──────────────────────────────────
            const usuarioId = parseInt(process.env.USUARIO_ID || '1')
            try {
                // Resolve @lid para número real (@s.whatsapp.net).
                // Fontes, em ordem: campos da própria mensagem (senderPn/participantPn) → mapa local.
                // OBS: sock.onWhatsApp() NÃO resolve LID (só aceita número), por isso não é usado.
                const ehLid = remoteJid.endsWith('@lid')
                let phoneJid = null
                if (ehLid) {
                    const candidato = msg.key.senderPn || msg.key.participantPn || msg.key.remoteJidAlt || lidMap[remoteJid]
                    if (candidato && candidato.endsWith('@s.whatsapp.net')) {
                        phoneJid = candidato
                        lidMap[remoteJid] = candidato
                        console.log(`🔄 LID resolvido: ${remoteJid} → ${phoneJid}`)
                    } else {
                        console.log(`⚠️ LID não resolvido ${remoteJid} (pushName=${pushName}) — API tentará lid_map`)
                    }
                }

                await axios.post(process.env.API_WEBHOOK_URL || 'http://api:8000/webhook/mensagem', {
                    usuario_id: usuarioId,
                    remoteJid,                 // JID original (pode ser @lid)
                    lid: ehLid ? remoteJid : null,
                    phoneJid,                  // telefone real, se resolvido
                    pushName,
                    text,
                    fromMe
                })
                console.log(`📨 Webhook enviado para IA (usuario_id=${usuarioId}) | ${phoneJid || remoteJid}`)
            } catch (e) {
                console.error('Erro ao chamar webhook IA:', e.message)
            }

            // ── Typebot (só roda se TYPEBOT_URL estiver configurado E USAR_TYPEBOT=true) ──
            if (TYPEBOT_URL && process.env.USAR_TYPEBOT === 'true') {
                try {
                    const { data } = await axios.post(TYPEBOT_URL, { message: text, remoteJid })
                    if (data.messages && data.messages.length > 0) {
                        for (const message of data.messages) {
                            await sock.sendPresenceUpdate('composing', remoteJid)
                            await new Promise(r => setTimeout(r, 800))
                            if (message.type === 'text') {
                                const responseText = message.content.richText.map(n => n.children.map(c => c.text).join('')).join('\n')
                                await sock.sendMessage(remoteJid, { text: responseText })
                                io.emit('nova_mensagem', { remoteJid, text: responseText, fromMe: true })
                            } else if (message.type === 'image') {
                                await sock.sendMessage(remoteJid, { image: { url: message.content.url } })
                                io.emit('nova_mensagem', { remoteJid, text: 'Imagem enviada', fromMe: true })
                            } else if (message.type === 'audio') {
                                await sock.sendMessage(remoteJid, { audio: { url: message.content.url }, mimetype: 'audio/mp4', ptt: true })
                                io.emit('nova_mensagem', { remoteJid, text: 'Áudio enviado', fromMe: true })
                            }
                        }
                    }
                } catch (error) {
                    console.error('❌ ERRO NA INTEGRAÇÃO COM TYPEBOT:', error.response?.data || error.message)
                }
            }
        }
    })
}

io.on('connection', (socket) => {
    console.log('Interface web conectada no WebSocket')

    // Se já tem QR pendente, envia imediatamente para quem acabou de conectar
    if (lastQR) {
        QRCode.toDataURL(lastQR).then(url => socket.emit('qr_code', { qr: url })).catch(() => {})
    }
    
    socket.on('enviar_resposta', async (data) => {
        if (!sockGlobal || !data.jid) return
        try {
            if (data.mediaBase64) {
                const matches = data.mediaBase64.match(/^data:([^;]+);base64,(.+)$/)
                if (!matches) return
                const mime   = matches[1]
                const buffer = Buffer.from(matches[2], 'base64')
                const caption = data.caption || ''
                if (data.mediaType === 'video') {
                    await sockGlobal.sendMessage(data.jid, { video: buffer, caption, mimetype: mime })
                } else {
                    await sockGlobal.sendMessage(data.jid, { image: buffer, caption, mimetype: mime })
                }
                io.emit('nova_mensagem', { remoteJid: data.jid, fromMe: true, mediaType: data.mediaType, mediaBase64: data.mediaBase64, caption })
            } else if (data.text) {
                await sockGlobal.sendMessage(data.jid, { text: data.text })
                io.emit('nova_mensagem', { remoteJid: data.jid, text: data.text, fromMe: true })
            }
        } catch (err) {
            console.error('Erro ao responder via painel:', err)
        }
    })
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

// Desconecta o numero atual, apaga a sessao e gera um QR novo
app.post('/logout', async (req, res) => {
    try {
        const antigo = currentSock
        currentSock = null          // handlers do socket antigo passam a ser ignorados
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
        res.json({ connected: true, number: sockGlobal.user.id.split(':')[0] })
    } else {
        res.json({ connected: false, number: "", qrPending: !!lastQR })
    }
})

app.post('/disparar', async (req, res) => {
    try {
        const { number, message, image, videoUrl } = req.body
        if (!sockGlobal) return res.status(503).json({ error: "WhatsApp não conectado." })
        if (!number || !message) return res.status(400).json({ error: "Número e mensagem são obrigatórios." })
        // Se vier JID completo (com @), usa direto; senão monta com @s.whatsapp.net
        const jid = number.includes('@') ? number : `${number}@s.whatsapp.net`
        await sockGlobal.sendPresenceUpdate('composing', jid)
        await new Promise(r => setTimeout(r, 1500))
        if (videoUrl) {
            await sockGlobal.sendMessage(jid, { video: { url: videoUrl }, caption: message })
        } else if (image) {
            await sockGlobal.sendMessage(jid, { image: Buffer.from(image, 'base64'), caption: message })
        } else {
            await sockGlobal.sendMessage(jid, { text: message })
        }
        io.emit('nova_mensagem', { remoteJid: jid, text: message, fromMe: true })
        console.log(`🚀 Mensagem enviada via API para: ${number}`)
        res.status(200).json({ status: "success", message: "Disparo efetuado" })
    } catch (error) {
        console.error("Falha no disparo via API:", error)
        res.status(500).json({ error: error.message })
    }
})

app.post('/ia-responder', async (req, res) => {
    try {
        const { number, message } = req.body
        if (!sockGlobal) return res.status(503).json({ error: "WhatsApp não conectado." })
        if (!number || !message) return res.status(400).json({ error: "number e message são obrigatórios." })
        const jid = number.includes('@') ? number : `${number}@s.whatsapp.net`
        await sockGlobal.sendPresenceUpdate('composing', jid)
        await new Promise(r => setTimeout(r, 1200))
        await sockGlobal.sendMessage(jid, { text: message })
        io.emit('nova_mensagem', { remoteJid: jid, text: message, fromMe: true })
        console.log(`🤖 IA Vendedora respondeu para: ${number}`)
        res.status(200).json({ status: "success" })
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
