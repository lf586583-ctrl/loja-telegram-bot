"""Integração com a API Pix da PagueZy (https://paguezy.com/api/v1)."""
import logging
import os

import httpx

log = logging.getLogger(__name__)

BASE_URL = os.environ.get("PAGUEZY_URL", "https://paguezy.com/api/v1").rstrip("/")
API_KEY = os.environ.get("PAGUEZY_API_KEY", "")
API_SECRET = os.environ.get("PAGUEZY_API_SECRET", "")

ATIVO = bool(API_KEY and API_SECRET)
SANDBOX = API_KEY.startswith("pk_test_")

STATUS_PAGO = {"paid", "approved", "completed", "confirmed", "succeeded", "success", "pago", "aprovado", "concluido"}
STATUS_FALHOU = {"canceled", "cancelled", "expired", "failed", "refused", "refunded", "cancelado", "expirado", "recusado"}


class ErroPagamento(Exception):
    pass


def _headers() -> dict:
    return {"X-Api-Key": API_KEY, "X-Api-Secret": API_SECRET, "Content-Type": "application/json",
            "Accept": "application/json"}


def _dados(resp: httpx.Response) -> dict:
    try:
        corpo = resp.json()
    except ValueError:
        raise ErroPagamento(f"Resposta inválida da PagueZy (HTTP {resp.status_code}).")
    if resp.status_code >= 400 or (isinstance(corpo, dict) and corpo.get("success") is False):
        msg = corpo.get("message") or corpo.get("error") if isinstance(corpo, dict) else None
        raise ErroPagamento(msg or f"Erro da PagueZy (HTTP {resp.status_code}).")
    # Algumas APIs embrulham o objeto em "data" ou "payment".
    for chave in ("data", "payment", "transaction"):
        if isinstance(corpo, dict) and isinstance(corpo.get(chave), dict):
            interno = corpo[chave]
            return {**corpo, **interno}
    return corpo if isinstance(corpo, dict) else {}


def _achar(d: dict, *nomes):
    """Procura o primeiro campo existente, também dentro de objetos aninhados (ex.: pix.qr_code)."""
    for nome in nomes:
        if d.get(nome):
            return d[nome]
    for v in d.values():
        if isinstance(v, dict):
            achado = _achar(v, *nomes)
            if achado:
                return achado
    return None


def _status(d: dict) -> str:
    s = _achar(d, "status", "payment_status", "state")
    return str(s or "").lower()


async def criar_cobranca(valor_reais: float) -> dict:
    """Cria uma cobrança Pix. Devolve {"id", "copia_cola", "qr_imagem", "status"}."""
    corpo = {"amount": int(round(valor_reais * 100)), "payment_method": "pix"}
    async with httpx.AsyncClient(timeout=20) as cli:
        resp = await cli.post(f"{BASE_URL}/payments", json=corpo, headers=_headers())
    d = _dados(resp)
    txid = _achar(d, "transaction_id", "id", "payment_id", "txid")
    copia_cola = _achar(d, "pix_copy_paste", "copy_paste", "copia_e_cola", "pix_code", "qr_code_text",
                        "emv", "brcode", "br_code", "payload", "qr_code", "qrcode")
    imagem = _achar(d, "qr_code_base64", "qrcode_base64", "qr_code_image", "qr_code_url", "qrcode_url", "image")
    if not txid or not copia_cola:
        log.error("Resposta inesperada da PagueZy: %s", d)
        raise ErroPagamento("Não consegui gerar o Pix agora. Tente de novo em instantes.")
    return {"id": str(txid), "copia_cola": str(copia_cola), "qr_imagem": imagem, "status": _status(d)}


async def consultar(txid: str) -> str:
    """Devolve 'pago', 'falhou' ou 'pendente'."""
    async with httpx.AsyncClient(timeout=20) as cli:
        resp = await cli.get(f"{BASE_URL}/payments/{txid}", headers=_headers())
    s = _status(_dados(resp))
    if s in STATUS_PAGO:
        return "pago"
    if s in STATUS_FALHOU:
        return "falhou"
    return "pendente"


async def simular_pago(txid: str):
    """Só no Sandbox: marca a cobrança como paga."""
    async with httpx.AsyncClient(timeout=20) as cli:
        resp = await cli.post(f"{BASE_URL}/payments/{txid}/simulate-paid", headers=_headers())
    _dados(resp)
