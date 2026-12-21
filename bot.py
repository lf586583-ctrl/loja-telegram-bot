"""Loja no Telegram: saldo, recarga via Pix, cupons, entrega automática e painel do dono.

Produtos e estoque são gerenciados pelo próprio Telegram (comandos do dono).
"""
import asyncio
import base64
import html
import json
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pagamento as pz
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Kb
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# ---------- Configuração ----------
BASE = Path(__file__).parent
TOKEN = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
         or os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TOKEN"))
CHAVE_PIX = os.environ.get("CHAVE_PIX", "")
# Sem chave Pix a loja fica em modo teste: recarga é simulada e os códigos são falsos.
# Com a PagueZy configurada, o Pix é automático (PAGUEZY_API_KEY e PAGUEZY_API_SECRET).
MODO_TESTE = not pz.ATIVO and os.environ.get("MODO_TESTE", "0" if CHAVE_PIX else "1") == "1"
DB = Path(os.environ.get("DB_PATH", BASE / "loja.db"))
VALIDADE_PEDIDO = timedelta(minutes=15)
RECARGA_MIN = float(os.environ.get("RECARGA_MIN", "2"))  # a PagueZy só aceita Pix a partir de R$ 2,00

e = html.escape  # escapa texto vindo de usuários antes de usar HTML


def brl(v: float) -> str:
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def agora() -> datetime:
    return datetime.now()


def valor_de(texto: str) -> float | None:
    try:
        v = round(float(texto.replace("R$", "").replace(" ", "").replace(",", ".")), 2)
        return v if v > 0 else None
    except ValueError:
        return None


# ---------- Banco de dados ----------
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS config (chave TEXT PRIMARY KEY, valor TEXT);
        CREATE TABLE IF NOT EXISTS clientes (
            id INTEGER PRIMARY KEY, nome TEXT, username TEXT,
            saldo REAL DEFAULT 0, criado_em TEXT);
        CREATE TABLE IF NOT EXISTS produtos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT, preco REAL,
            descricao TEXT, ativo INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS estoque (
            id INTEGER PRIMARY KEY AUTOINCREMENT, produto_id INTEGER, codigo TEXT,
            vendido_para INTEGER, vendido_em TEXT);
        CREATE TABLE IF NOT EXISTS compras (
            id INTEGER PRIMARY KEY AUTOINCREMENT, cliente_id INTEGER, produto_id INTEGER,
            nome_produto TEXT, codigo TEXT, preco REAL, criado_em TEXT);
        CREATE TABLE IF NOT EXISTS recargas (
            id INTEGER PRIMARY KEY AUTOINCREMENT, cliente_id INTEGER, valor REAL,
            status TEXT, criado_em TEXT);
        CREATE TABLE IF NOT EXISTS cupons (
            codigo TEXT PRIMARY KEY, valor REAL, usos_restantes INTEGER, criado_em TEXT);
        CREATE TABLE IF NOT EXISTS cupons_usados (codigo TEXT, cliente_id INTEGER,
            PRIMARY KEY (codigo, cliente_id));
        """
    )
    try:
        con.execute("ALTER TABLE recargas ADD COLUMN txid TEXT")
    except sqlite3.OperationalError:
        pass  # já existe
    return con


def config_get(chave: str) -> str | None:
    with db() as con:
        r = con.execute("SELECT valor FROM config WHERE chave=?", (chave,)).fetchone()
        return r["valor"] if r else None


def config_set(chave: str, valor: str):
    with db() as con:
        con.execute("INSERT OR REPLACE INTO config VALUES (?,?)", (chave, valor))


def dono_id() -> int:
    env = os.environ.get("ADMIN_ID", "")
    if env.isdigit():
        return int(env)
    salvo = config_get("dono")
    return int(salvo) if salvo else 0


def eh_dono(update: Update) -> bool:
    d = dono_id()
    return bool(d) and update.effective_user.id == d


def preparar_banco():
    """Cria o código de dono e os produtos de exemplo na primeira vez."""
    with db() as con:
        if not con.execute("SELECT 1 FROM config WHERE chave='codigo_dono'").fetchone():
            con.execute("INSERT INTO config VALUES ('codigo_dono', ?)", (secrets.token_hex(4),))
        if not con.execute("SELECT 1 FROM produtos").fetchone():
            arq = BASE / "produtos.json"
            exemplos = json.loads(arq.read_text(encoding="utf-8")) if arq.exists() else []
            for p in exemplos:
                cur = con.execute("INSERT INTO produtos (nome, preco, descricao) VALUES (?,?,?)",
                                  (p["nome"], p["preco"], p.get("descricao", "")))
                if MODO_TESTE:
                    con.executemany("INSERT INTO estoque (produto_id, codigo) VALUES (?,?)",
                                    [(cur.lastrowid, f"TESTE-{secrets.token_hex(3).upper()}") for _ in range(4)])
    if not dono_id():
        log.info("Para virar dono da loja, mande ao bot: /dono %s", config_get("codigo_dono"))


def registrar(user):
    with db() as con:
        con.execute(
            "INSERT INTO clientes (id, nome, username, criado_em) VALUES (?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET nome=excluded.nome, username=excluded.username",
            (user.id, user.first_name, user.username, agora().isoformat(timespec="seconds")),
        )


def saldo_de(uid: int) -> float:
    with db() as con:
        r = con.execute("SELECT saldo FROM clientes WHERE id=?", (uid,)).fetchone()
        return r["saldo"] if r else 0.0


def produtos_ativos() -> list:
    with db() as con:
        return con.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM estoque s WHERE s.produto_id=p.id AND s.vendido_para IS NULL) AS qtd "
            "FROM produtos p WHERE ativo=1 ORDER BY id").fetchall()


def produto(pid: int):
    with db() as con:
        return con.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM estoque s WHERE s.produto_id=p.id AND s.vendido_para IS NULL) AS qtd "
            "FROM produtos p WHERE id=? AND ativo=1", (pid,)).fetchone()


# ---------- Telas ----------
BTN_MENU = Btn("🔙 Menu", callback_data="menu")


def teclado_menu() -> Kb:
    return Kb([
        [Btn("🛒 Ver produtos", callback_data="produtos")],
        [Btn("💰 Recarregar", callback_data="recarregar"), Btn("🎁 Usar cupom", callback_data="cupom")],
        [Btn("📦 Minhas compras", callback_data="compras")],
    ])


def texto_menu(user) -> str:
    t = f"Olá, {e(user.first_name)}! 👋\n\n💰 Seu saldo: <b>{brl(saldo_de(user.id))}</b>"
    if MODO_TESTE:
        t += "\n\n🧪 <i>Loja em teste: nada é cobrado e os códigos são falsos.</i>"
    return t


async def mostrar(update: Update, texto: str, teclado: Kb | None = None, nova: bool = False):
    """Edita a mensagem do botão tocado; em comandos, envia mensagem nova."""
    q = update.callback_query
    if q and not nova:
        await q.edit_message_text(texto, reply_markup=teclado, parse_mode=ParseMode.HTML)
    else:
        await update.effective_chat.send_message(texto, reply_markup=teclado, parse_mode=ParseMode.HTML)


# ---------- Cliente ----------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    registrar(update.effective_user)
    ctx.user_data.pop("esperando", None)
    await mostrar(update, texto_menu(update.effective_user), teclado_menu())


async def botoes(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = update.effective_user
    registrar(user)
    data = q.data
    ctx.user_data.pop("esperando", None)

    if data.startswith("adm:"):
        return await aprovar_recarga(update, ctx)
    await q.answer()

    if data == "menu":
        await mostrar(update, texto_menu(user), teclado_menu())

    elif data == "produtos":
        lista = produtos_ativos()
        if not lista:
            return await mostrar(update, "🛒 Nenhum produto disponível no momento.", Kb([[BTN_MENU]]))
        linhas = [[Btn(f"{p['nome']} · {brl(p['preco'])}", callback_data=f"ver:{p['id']}")] for p in lista]
        linhas.append([BTN_MENU])
        await mostrar(update, "🛒 <b>Produtos</b>", Kb(linhas))

    elif data.startswith("ver:"):
        p = produto(int(data[4:]))
        if not p:
            return await mostrar(update, "Esse produto não está mais disponível.", Kb([[BTN_MENU]]))
        if p["qtd"] > 0:
            acao = Btn(f"✅ Comprar · {brl(p['preco'])}", callback_data=f"comprar:{p['id']}")
        else:
            acao = Btn("❌ Esgotado", callback_data=f"ver:{p['id']}")
        await mostrar(
            update,
            f"<b>{e(p['nome'])}</b>\n\n{e(p['descricao'] or '')}\n\n"
            f"💵 Preço: <b>{brl(p['preco'])}</b>\n📦 Estoque: {p['qtd']}\n💰 Seu saldo: {brl(saldo_de(user.id))}",
            Kb([[acao], [Btn("🛒 Produtos", callback_data="produtos"), BTN_MENU]]),
        )

    elif data.startswith("comprar:"):
        await comprar(update, ctx, int(data[8:]))

    elif data == "recarregar":
        ctx.user_data["esperando"] = "valor"
        await mostrar(update, "Quanto você quer colocar? Escreva só o valor, por exemplo: <b>20</b>",
                      Kb([[BTN_MENU]]))

    elif data == "cupom":
        ctx.user_data["esperando"] = "cupom"
        await mostrar(update, "🎁 Escreva o código do cupom:", Kb([[BTN_MENU]]))

    elif data == "compras":
        with db() as con:
            rows = con.execute("SELECT * FROM compras WHERE cliente_id=? ORDER BY id DESC LIMIT 10",
                               (user.id,)).fetchall()
        if not rows:
            texto = "📦 Você ainda não fez nenhuma compra."
        else:
            texto = "📦 <b>Minhas compras</b>\n\n" + "\n\n".join(
                f"<b>{e(r['nome_produto'])}</b> · {brl(r['preco'])}\n🔑 <code>{e(r['codigo'])}</code>\n"
                f"📅 {r['criado_em'][:16].replace('T', ' ')}" for r in rows)
        await mostrar(update, texto, Kb([[BTN_MENU]]))

    elif data.startswith("simular:"):
        await simular_pagamento(update, ctx, int(data[8:]))

    elif data.startswith("verificar:"):
        await verificar_pagamento(update, ctx, int(data[10:]))

    elif data.startswith("cancelar:"):
        with db() as con:
            con.execute("UPDATE recargas SET status='cancelada' WHERE id=? AND cliente_id=? AND status='pendente'",
                        (int(data[9:]), user.id))
        await mostrar(update, "❌ Pedido cancelado.", Kb([[BTN_MENU]]))


async def comprar(update: Update, ctx, pid: int):
    user = update.effective_user
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        p = con.execute("SELECT * FROM produtos WHERE id=? AND ativo=1", (pid,)).fetchone()
        if not p:
            con.rollback()
            return await mostrar(update, "Esse produto não está mais disponível.", Kb([[BTN_MENU]]))
        saldo = con.execute("SELECT saldo FROM clientes WHERE id=?", (user.id,)).fetchone()["saldo"]
        if saldo < p["preco"]:
            con.rollback()
            return await mostrar(
                update,
                f"❌ Saldo insuficiente.\n\nPreço: <b>{brl(p['preco'])}</b>\nSeu saldo: <b>{brl(saldo)}</b>",
                Kb([[Btn("💰 Recarregar", callback_data="recarregar")], [BTN_MENU]]))
        item = con.execute("SELECT * FROM estoque WHERE produto_id=? AND vendido_para IS NULL ORDER BY id LIMIT 1",
                           (pid,)).fetchone()
        if not item:
            con.rollback()
            return await mostrar(update, "❌ Esgotou agora há pouco. Seu saldo não foi descontado.", Kb([[BTN_MENU]]))
        quando = agora().isoformat(timespec="seconds")
        con.execute("UPDATE estoque SET vendido_para=?, vendido_em=? WHERE id=?", (user.id, quando, item["id"]))
        con.execute("UPDATE clientes SET saldo=saldo-? WHERE id=?", (p["preco"], user.id))
        con.execute("INSERT INTO compras (cliente_id, produto_id, nome_produto, codigo, preco, criado_em) "
                    "VALUES (?,?,?,?,?,?)", (user.id, pid, p["nome"], item["codigo"], p["preco"], quando))
        restante = con.execute("SELECT COUNT(*) FROM estoque WHERE produto_id=? AND vendido_para IS NULL",
                               (pid,)).fetchone()[0]
        con.commit()
    finally:
        con.close()

    await mostrar(
        update,
        f"✅ <b>Compra feita!</b>\n\n{e(p['nome'])}\n🔑 Seu código:\n<code>{e(item['codigo'])}</code>\n\n"
        f"💰 Saldo restante: <b>{brl(saldo_de(user.id))}</b>\n\n<i>Toque no código para copiar.</i>",
        Kb([[Btn("📦 Minhas compras", callback_data="compras"), BTN_MENU]]))
    if dono_id() and dono_id() != user.id:
        aviso = "\n⚠️ Estoque acabou!" if restante == 0 else f"\n📦 Restam {restante}."
        quem = f"@{user.username}" if user.username else e(user.first_name)
        await ctx.bot.send_message(dono_id(), f"🛒 Venda: {e(p['nome'])} · {brl(p['preco'])}\n👤 {quem}{aviso}",
                                   parse_mode=ParseMode.HTML)


async def criar_recarga(update: Update, ctx, valor: float):
    user = update.effective_user
    with db() as con:
        rid = con.execute("INSERT INTO recargas (cliente_id, valor, status, criado_em) VALUES (?,?,?,?)",
                          (user.id, valor, "pendente", agora().isoformat(timespec="seconds"))).lastrowid
    ctx.user_data.pop("esperando", None)
    if pz.ATIVO:
        return await recarga_pix_automatico(update, ctx, rid, valor)
    if MODO_TESTE:
        texto = (f"💠 <b>Pedido {rid}</b>\nRecarga de saldo\nValor: <b>{brl(valor)}</b>\n\n"
                 "Aqui vai aparecer o Pix de verdade. Por enquanto, use o botão para fingir que pagou.\n"
                 "⏱️ Vale por 15 minutos.")
        teclado = Kb([[Btn("✅ Simular pagamento", callback_data=f"simular:{rid}")],
                      [Btn("❌ Cancelar", callback_data=f"cancelar:{rid}")]])
    else:
        texto = (f"💠 <b>Pedido {rid}</b>\nRecarga de saldo\nValor: <b>{brl(valor)}</b>\n\n"
                 f"1️⃣ Pague via Pix para a chave:\n<code>{e(CHAVE_PIX)}</code>\n\n"
                 "2️⃣ Envie o comprovante (foto ou PDF) aqui no chat.\n\n"
                 "Assim que conferirmos, o saldo entra na sua conta. ⏱️ Vale por 15 minutos.")
        teclado = Kb([[Btn("❌ Cancelar", callback_data=f"cancelar:{rid}")]])
    await mostrar(update, texto, teclado, nova=True)


async def recarga_pix_automatico(update: Update, ctx, rid: int, valor: float):
    try:
        cob = await pz.criar_cobranca(valor)
    except Exception as erro:
        log.exception("Falha ao criar cobrança PagueZy")
        with db() as con:
            con.execute("UPDATE recargas SET status='erro' WHERE id=?", (rid,))
        msg = str(erro) if isinstance(erro, pz.ErroPagamento) else "Não consegui gerar o Pix agora."
        return await mostrar(update, f"❌ {e(msg)}\nTente de novo em instantes.", Kb([[BTN_MENU]]), nova=True)
    with db() as con:
        con.execute("UPDATE recargas SET txid=? WHERE id=?", (cob["id"], rid))

    img = cob.get("qr_imagem")
    if isinstance(img, str) and img:
        try:
            if img.startswith("http"):
                await update.effective_chat.send_photo(img)
            else:
                await update.effective_chat.send_photo(base64.b64decode(img.split(",", 1)[-1]))
        except Exception as erro:  # QR é opcional: o copia e cola basta
            log.warning("Não consegui enviar o QR code: %s", erro)

    linhas = [[Btn("🔄 Já paguei", callback_data=f"verificar:{rid}")]]
    if pz.SANDBOX:
        linhas.insert(0, [Btn("✅ Simular pagamento (sandbox)", callback_data=f"simular:{rid}")])
    linhas.append([Btn("❌ Cancelar", callback_data=f"cancelar:{rid}")])
    await mostrar(
        update,
        f"💠 <b>Pedido {rid}</b>\nRecarga de saldo\nValor: <b>{brl(valor)}</b>\n\n"
        f"📋 <b>Pix copia e cola</b> (toque para copiar):\n<code>{e(cob['copia_cola'])}</code>\n\n"
        "Pague no app do seu banco. O saldo entra <b>sozinho</b> assim que o Pix for confirmado. ⚡",
        Kb(linhas), nova=True)


async def avisar_credito(bot, rid: int, uid: int, valor: float):
    await bot.send_message(uid, f"✅ Pagamento recebido! Seu saldo agora é <b>{brl(saldo_de(uid))}</b>.",
                           parse_mode=ParseMode.HTML,
                           reply_markup=Kb([[Btn("🛒 Ver produtos", callback_data="produtos"), BTN_MENU]]))
    if dono_id() and dono_id() != uid:
        await bot.send_message(dono_id(), f"💰 Pix recebido: pedido {rid} · {brl(valor)} (cliente {uid})")


async def checar_recarga(bot, r) -> str:
    """Consulta a PagueZy e credita se pago. Devolve 'pago', 'falhou' ou 'pendente'."""
    situacao = await pz.consultar(r["txid"])
    if situacao == "pago":
        res = creditar_recarga(r["id"], confirmado_pelo_banco=True)
        if not isinstance(res, str):
            await avisar_credito(bot, r["id"], *res)
    elif situacao == "falhou":
        with db() as con:
            con.execute("UPDATE recargas SET status='expirada' WHERE id=? AND status='pendente'", (r["id"],))
    return situacao


async def verificar_pagamento(update: Update, ctx, rid: int):
    with db() as con:
        r = con.execute("SELECT * FROM recargas WHERE id=? AND cliente_id=?", (rid, update.effective_user.id)).fetchone()
    if not r or not r["txid"]:
        return await update.callback_query.answer("Pedido não encontrado.", show_alert=True)
    if r["status"] == "paga":
        return await update.callback_query.answer("Esse pedido já foi pago. ✅", show_alert=True)
    try:
        situacao = await checar_recarga(ctx.bot, r)
    except Exception:
        log.exception("Falha ao consultar PagueZy")
        return await update.callback_query.answer("Não consegui consultar agora. Tente de novo.", show_alert=True)
    if situacao == "pendente":
        await update.callback_query.answer("Ainda não recebemos o Pix. Se já pagou, aguarde alguns segundos.",
                                           show_alert=True)


async def vigiar_pagamentos(app: Application):
    """Confere as recargas Pix pendentes a cada 15 segundos."""
    while True:
        await asyncio.sleep(15)
        try:
            limite = (agora() - timedelta(hours=24)).isoformat(timespec="seconds")
            with db() as con:
                con.execute("UPDATE recargas SET status='expirada' WHERE status='pendente' AND criado_em < ?",
                            (limite,))
                pendentes = con.execute(
                    "SELECT * FROM recargas WHERE txid IS NOT NULL AND status IN ('pendente','cancelada') "
                    "AND criado_em >= ?", (limite,)).fetchall()
            for r in pendentes:
                try:
                    await checar_recarga(app.bot, r)
                except Exception as erro:
                    log.warning("Consulta do pedido %s falhou: %s", r["id"], erro)
        except Exception:
            log.exception("Erro no vigia de pagamentos")


def creditar_recarga(rid: int, exigir_cliente: int | None = None, checar_validade: bool = False,
                     confirmado_pelo_banco: bool = False):
    """Marca a recarga como paga e credita o saldo. Devolve (cliente_id, valor) ou um texto de erro."""
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        r = con.execute("SELECT * FROM recargas WHERE id=?", (rid,)).fetchone()
        if not r or (exigir_cliente and r["cliente_id"] != exigir_cliente):
            con.rollback()
            return "Pedido não encontrado."
        # Pix confirmado pelo banco sempre vale, mesmo se o cliente cancelou ou o pedido expirou.
        aceitos = ("pendente", "cancelada", "expirada") if confirmado_pelo_banco else ("pendente",)
        if r["status"] not in aceitos:
            con.rollback()
            return f"Esse pedido não está mais pendente ({r['status']})."
        if checar_validade and agora() - datetime.fromisoformat(r["criado_em"]) > VALIDADE_PEDIDO:
            con.execute("UPDATE recargas SET status='expirada' WHERE id=?", (rid,))
            con.commit()
            return "⏱️ Esse pedido expirou. Faça uma nova recarga."
        con.execute("UPDATE recargas SET status='paga' WHERE id=?", (rid,))
        con.execute("UPDATE clientes SET saldo=saldo+? WHERE id=?", (r["valor"], r["cliente_id"]))
        con.commit()
        return r["cliente_id"], r["valor"]
    finally:
        con.close()


async def simular_pagamento(update: Update, ctx, rid: int):
    if pz.ATIVO and pz.SANDBOX:
        with db() as con:
            r = con.execute("SELECT * FROM recargas WHERE id=? AND cliente_id=?",
                            (rid, update.effective_user.id)).fetchone()
        if not r or not r["txid"]:
            return
        try:
            await pz.simular_pago(r["txid"])
            await asyncio.sleep(1)
            situacao = await checar_recarga(ctx.bot, r)
        except Exception as erro:
            log.exception("Falha ao simular pagamento")
            return await update.callback_query.answer(f"Erro: {erro}"[:190], show_alert=True)
        if situacao == "pendente":
            await update.callback_query.answer("Simulado! O saldo entra em alguns segundos.", show_alert=True)
        return
    if not MODO_TESTE:
        return
    res = creditar_recarga(rid, exigir_cliente=update.effective_user.id, checar_validade=True)
    if isinstance(res, str):
        return await mostrar(update, res, Kb([[BTN_MENU]]))
    await mostrar(update, f"✅ Pagamento recebido! Seu saldo agora é <b>{brl(saldo_de(res[0]))}</b>.",
                  Kb([[Btn("🛒 Ver produtos", callback_data="produtos"), BTN_MENU]]))


async def comprovante(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if MODO_TESTE or not dono_id() or eh_dono(update):
        return
    if pz.ATIVO:
        return await update.message.reply_text(
            "Não precisa mandar comprovante: o Pix é confirmado automaticamente e o saldo entra sozinho. ⚡")
    registrar(user)
    with db() as con:
        r = con.execute("SELECT * FROM recargas WHERE cliente_id=? AND status='pendente' ORDER BY id DESC LIMIT 1",
                        (user.id,)).fetchone()
    if not r:
        return await update.message.reply_text(
            "Não achei recarga aberta. Toque em 💰 Recarregar, escolha o valor e depois mande o comprovante.")
    quem = f"@{user.username}" if user.username else e(user.first_name)
    await update.message.forward(dono_id())
    await ctx.bot.send_message(
        dono_id(),
        f"📎 Comprovante do <b>pedido {r['id']}</b>\n👤 {quem} (id {user.id})\n💵 Valor: <b>{brl(r['valor'])}</b>\n\n"
        "Confira no seu banco antes de aprovar.",
        parse_mode=ParseMode.HTML,
        reply_markup=Kb([[Btn(f"✅ Aprovar {brl(r['valor'])}", callback_data=f"adm:ok:{r['id']}"),
                          Btn("❌ Recusar", callback_data=f"adm:nao:{r['id']}")]]))
    await update.message.reply_text("📩 Comprovante recebido! Assim que conferirmos, seu saldo é liberado.")


async def aprovar_recarga(update: Update, ctx):
    q = update.callback_query
    if not eh_dono(update):
        return await q.answer("Só o dono pode fazer isso.", show_alert=True)
    await q.answer()
    _, acao, rid = q.data.split(":")
    rid = int(rid)
    if acao == "ok":
        res = creditar_recarga(rid)
        if isinstance(res, str):
            return await q.edit_message_text(res)
        uid, valor = res
        await ctx.bot.send_message(uid, f"✅ Pagamento recebido! Seu saldo agora é <b>{brl(saldo_de(uid))}</b>.",
                                   parse_mode=ParseMode.HTML,
                                   reply_markup=Kb([[Btn("🛒 Ver produtos", callback_data="produtos"), BTN_MENU]]))
        await q.edit_message_text(f"✅ Pedido {rid} aprovado ({brl(valor)}).")
    else:
        with db() as con:
            r = con.execute("SELECT cliente_id FROM recargas WHERE id=? AND status='pendente'", (rid,)).fetchone()
            con.execute("UPDATE recargas SET status='recusada' WHERE id=? AND status='pendente'", (rid,))
        if r:
            await ctx.bot.send_message(r["cliente_id"], f"❌ O pagamento do pedido {rid} não foi confirmado. "
                                                         "Se você já pagou, fale com a loja.")
        await q.edit_message_text(f"❌ Pedido {rid} recusado.")


async def usar_cupom(update: Update, codigo: str):
    user = update.effective_user
    codigo = codigo.strip().upper()
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        c = con.execute("SELECT * FROM cupons WHERE codigo=?", (codigo,)).fetchone()
        if not c or c["usos_restantes"] <= 0:
            con.rollback()
            return await mostrar(update, "❌ Cupom inválido ou esgotado.", Kb([[BTN_MENU]]))
        if con.execute("SELECT 1 FROM cupons_usados WHERE codigo=? AND cliente_id=?", (codigo, user.id)).fetchone():
            con.rollback()
            return await mostrar(update, "❌ Você já usou esse cupom.", Kb([[BTN_MENU]]))
        con.execute("UPDATE cupons SET usos_restantes=usos_restantes-1 WHERE codigo=?", (codigo,))
        con.execute("INSERT INTO cupons_usados VALUES (?,?)", (codigo, user.id))
        con.execute("UPDATE clientes SET saldo=saldo+? WHERE id=?", (c["valor"], user.id))
        con.commit()
    finally:
        con.close()
    await mostrar(update, f"🎁 Cupom aplicado! Você ganhou <b>{brl(c['valor'])}</b>.\n"
                          f"💰 Saldo agora: <b>{brl(saldo_de(user.id))}</b>",
                  Kb([[Btn("🛒 Ver produtos", callback_data="produtos"), BTN_MENU]]))


async def texto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    registrar(update.effective_user)
    esperando = ctx.user_data.get("esperando")
    msg = update.message.text.strip()
    if esperando == "valor":
        v = valor_de(msg)
        if v is None or v < RECARGA_MIN:
            return await update.message.reply_text(f"Valor inválido. Escreva só o número, por exemplo: 20 "
                                                   f"(mínimo {brl(RECARGA_MIN)}).")
        await criar_recarga(update, ctx, v)
    elif esperando == "cupom":
        ctx.user_data.pop("esperando", None)
        await usar_cupom(update, msg)
    else:
        await start(update, ctx)


# ---------- Dono ----------
AJUDA_DONO = (
    "<b>Comandos</b>\n"
    "<code>/novo Nome | 49,90 | descrição</code>\n"
    "<code>/preco 1 39,90</code>\n"
    "<code>/remover 1</code>\n"
    "<code>/cupom 10</code> (cupom de R$ 10; para vários usos: <code>/cupom 10 5</code>)\n"
    "<code>/estoque 1</code> e, nas linhas de baixo, um código por linha\n"
    "<code>/saldo ID 20</code> (dá ou tira saldo de um cliente)\n\n"
    "O número é o do produto na lista acima."
)


async def dono_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if dono_id():
        if eh_dono(update):
            return await painel(update, ctx)
        return await update.message.reply_text("Esta loja já tem dono.")
    if ctx.args and secrets.compare_digest(ctx.args[0], config_get("codigo_dono") or ""):
        config_set("dono", str(update.effective_user.id))
        await update.message.reply_text("👑 Pronto, você é o dono da loja!")
        return await painel(update, ctx)
    await update.message.reply_text("Código inválido.")


async def painel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_dono(update):
        return
    with db() as con:
        n_vendas, total = con.execute("SELECT COUNT(*), COALESCE(SUM(preco),0) FROM compras").fetchone()
        clientes = con.execute("SELECT COUNT(*) FROM clientes").fetchone()[0]
    lista = "\n".join(f"<b>{p['id']}</b>. {e(p['nome'])} · {brl(p['preco'])} · estoque {p['qtd']}"
                      for p in produtos_ativos()) or "(nenhum produto)"
    modo = ("\n🧪 Modo teste ligado (defina CHAVE_PIX ou a PagueZy para vender de verdade)." if MODO_TESTE
            else "\n🧪 PagueZy em SANDBOX (Pix de teste)." if pz.SANDBOX else "")
    await update.effective_chat.send_message(
        f"🛠️ <b>Painel do dono</b>{modo}\n\nVendas: <b>{n_vendas}</b> ({brl(total)})\nClientes: <b>{clientes}</b>\n\n"
        f"{lista}\n\n{AJUDA_DONO}", parse_mode=ParseMode.HTML)


async def novo_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_dono(update):
        return
    partes = [x.strip() for x in update.message.text.partition(" ")[2].split("|")]
    if len(partes) < 2 or not partes[0] or valor_de(partes[1]) is None:
        return await update.message.reply_text("Use: /novo Nome | 49,90 | descrição")
    with db() as con:
        pid = con.execute("INSERT INTO produtos (nome, preco, descricao) VALUES (?,?,?)",
                          (partes[0][:80], valor_de(partes[1]), partes[2] if len(partes) > 2 else "")).lastrowid
    await update.message.reply_text(f"✅ Produto {pid} criado. Agora adicione códigos com /estoque {pid}")


async def preco_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_dono(update):
        return
    if len(ctx.args) < 2 or not ctx.args[0].isdigit() or valor_de(ctx.args[1]) is None:
        return await update.message.reply_text("Use: /preco 1 39,90")
    with db() as con:
        n = con.execute("UPDATE produtos SET preco=? WHERE id=? AND ativo=1",
                        (valor_de(ctx.args[1]), int(ctx.args[0]))).rowcount
    await update.message.reply_text("✅ Preço atualizado." if n else "Produto não encontrado.")


async def remover_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_dono(update):
        return
    if not ctx.args or not ctx.args[0].isdigit():
        return await update.message.reply_text("Use: /remover 1")
    with db() as con:
        n = con.execute("UPDATE produtos SET ativo=0 WHERE id=? AND ativo=1", (int(ctx.args[0]),)).rowcount
    await update.message.reply_text("🗑️ Produto removido da loja." if n else "Produto não encontrado.")


async def estoque_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_dono(update):
        return
    linhas = update.message.text.split("\n")
    cab = linhas[0].split()
    if len(cab) < 2 or not cab[1].isdigit() or not produto(int(cab[1])):
        return await update.message.reply_text("Use (tudo na mesma mensagem):\n/estoque 1\nCODIGO-1\nCODIGO-2")
    codigos = [c.strip() for c in linhas[1:] if c.strip()]
    if not codigos:
        return await update.message.reply_text("Coloque os códigos nas linhas de baixo, um por linha.")
    pid = int(cab[1])
    with db() as con:
        con.executemany("INSERT INTO estoque (produto_id, codigo) VALUES (?,?)", [(pid, c) for c in codigos])
    try:
        await update.message.delete()  # não deixa os códigos expostos no chat
    except Exception:
        pass
    await update.effective_chat.send_message(
        f"✅ {len(codigos)} código(s) adicionado(s) em {e(produto(pid)['nome'])}. Estoque: {produto(pid)['qtd']}",
        parse_mode=ParseMode.HTML)


async def cupom_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_dono(update):
        return
    valor = valor_de(ctx.args[0]) if ctx.args else None
    usos = int(ctx.args[1]) if len(ctx.args) > 1 and ctx.args[1].isdigit() else 1
    if valor is None:
        return await update.message.reply_text("Use: /cupom 10  (ou /cupom 10 5 para 5 usos)")
    codigo = secrets.token_hex(3).upper()
    with db() as con:
        con.execute("INSERT INTO cupons VALUES (?,?,?,?)", (codigo, valor, usos, agora().isoformat()))
    await update.message.reply_text(f"🎁 Cupom criado: <code>{codigo}</code>\nValor: {brl(valor)} · usos: {usos}",
                                    parse_mode=ParseMode.HTML)


async def saldo_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_dono(update):
        return
    if len(ctx.args) < 2 or not ctx.args[0].isdigit():
        return await update.message.reply_text("Use: /saldo ID_DO_CLIENTE 20  (ou -20 para tirar)")
    try:
        valor = round(float(ctx.args[1].replace(",", ".")), 2)
    except ValueError:
        return await update.message.reply_text("Valor inválido.")
    with db() as con:
        n = con.execute("UPDATE clientes SET saldo=saldo+? WHERE id=?", (valor, int(ctx.args[0]))).rowcount
    if not n:
        return await update.message.reply_text("Cliente não encontrado (ele precisa ter mandado /start).")
    await update.message.reply_text(f"Saldo do cliente agora: {brl(saldo_de(int(ctx.args[0])))}")


def main():
    if not TOKEN:
        raise SystemExit("Defina a variável de ambiente BOT_TOKEN com o token do @BotFather.")
    preparar_banco()
    async def ao_iniciar(app: Application):
        if pz.ATIVO:
            app.create_task(vigiar_pagamentos(app))

    app = Application.builder().token(TOKEN).post_init(ao_iniciar).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("dono", dono_cmd))
    app.add_handler(CommandHandler("painel", painel))
    app.add_handler(CommandHandler("novo", novo_cmd))
    app.add_handler(CommandHandler("preco", preco_cmd))
    app.add_handler(CommandHandler("remover", remover_cmd))
    app.add_handler(CommandHandler("estoque", estoque_cmd))
    app.add_handler(CommandHandler("cupom", cupom_cmd))
    app.add_handler(CommandHandler("saldo", saldo_cmd))
    app.add_handler(CallbackQueryHandler(botoes))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, comprovante))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, texto))
    log.info("Bot rodando (modo %s)...", "PIX AUTOMÁTICO" + (" SANDBOX" if pz.SANDBOX else "") if pz.ATIVO
             else "TESTE" if MODO_TESTE else "PIX MANUAL")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
