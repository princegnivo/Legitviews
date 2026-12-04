"""À COPIER dans ton bot (python-telegram-bot >= 21). Ce fichier ne modifie rien tout seul.

1) Ajoute dans ton .env :   WEBAPP_URL=https://TON-COMPTE.github.io/TON-DEPOT/
2) Colle ces fonctions dans un de tes handlers, puis enregistre la commande avec :
       app.add_handler(CommandHandler("chart", chart_cmd))
   (si ton filtre `guard` limite les commandes, autorise aussi /chart)
3) Facultatif : bouton de menu permanent à côté du champ de message, à appeler une fois au démarrage :
       await set_chart_menu(app)
"""
import os

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Update, WebAppInfo
from telegram.ext import Application, ContextTypes

WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()


async def chart_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/chart : ouvre le graphique en mini-app (conversation privée avec le bot)."""
    if not WEBAPP_URL:
        await update.message.reply_text("WEBAPP_URL n'est pas configuré.")
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📈 Ouvrir le graphique", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await update.message.reply_text("Graphique en direct : devises réelles et OTC, indicateurs, alertes.", reply_markup=kb)


async def set_chart_menu(app: Application) -> None:
    """Bouton « Graphique » dans le menu du bot, pour tous les utilisateurs."""
    if WEBAPP_URL:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Graphique", web_app=WebAppInfo(url=WEBAPP_URL)))
