# Loja no Telegram

Bot de loja com saldo, recarga via Pix, cupons, entrega automática de códigos e painel do dono.

## Para o cliente
- 🛒 **Ver produtos**: lista com preço; ao comprar, o código chega na hora
- 💰 **Recarregar**: escolhe o valor, paga o Pix e envia o comprovante
- 🎁 **Usar cupom**: digita o código e ganha saldo
- 📦 **Minhas compras**: histórico com os códigos

## Para o dono
1. Na primeira vez que o bot roda, ele mostra no log: `Para virar dono da loja, mande ao bot: /dono CODIGO`
2. Mande esse comando ao bot e pronto (ou defina a variável `ADMIN_ID`).
3. `/painel` mostra vendas, clientes, produtos e os comandos:
   - `/novo Nome | 49,90 | descrição`
   - `/preco 1 39,90`
   - `/remover 1`
   - `/estoque 1` e, nas linhas de baixo, um código por linha
   - `/cupom 10` (ou `/cupom 10 5` para 5 usos)
   - `/saldo ID 20` (dá ou tira saldo de um cliente)
4. Quando um cliente envia comprovante, chega para você com botões **Aprovar** / **Recusar**.

## Variáveis de ambiente
| Nome | Para quê |
|---|---|
| `BOT_TOKEN` | token do @BotFather (no FadeHost já vem configurado) |
| `CHAVE_PIX` | sua chave Pix. **Sem ela a loja fica em modo teste** |
| `ADMIN_ID` | opcional: seu ID do Telegram (em vez de usar /dono) |
| `DB_PATH` | opcional: onde salvar o banco (padrão `loja.db`) |

## Rodar no computador
```bash
pip install -r requirements.txt
BOT_TOKEN="seu-token" python bot.py
```
