"""
Однократная настройка webhook. Запустите в Bash-консоли PythonAnywhere
после создания config.py и веб-приложения:

    cd ~/telegram-calendar-bot/pythonanywhere_app
    python setup_webhook.py
"""
import requests

from app import DOMAIN, SECRET, TOKEN

url = f"https://{DOMAIN}/webhook/{SECRET}"
resp = requests.post(
    f"https://api.telegram.org/bot{TOKEN}/setWebhook",
    json={"url": url, "allowed_updates": ["message", "callback_query"]},
    timeout=15,
)
print("Webhook URL:", url)
print("setWebhook:", resp.text)
print("getWebhookInfo:", requests.get(f"https://api.telegram.org/bot{TOKEN}/getWebhookInfo", timeout=15).text)
