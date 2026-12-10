import math
import os
import time

import requests


class WebhookRejected(RuntimeError):
    """Discordが送信を受理しなかったことを示す。"""


def send_message(content: str) -> None:
    """Discord Webhookを利用してメッセージを送信する。"""

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")

    if not webhook_url:
        raise WebhookRejected(
            "DISCORD_WEBHOOK_URL is not configured."
        )

    if not content:
        raise ValueError("Message is empty.")

    if len(content.encode("utf-16-le")) // 2 > 2000:
        raise ValueError("Message exceeds Discord's character limit.")

    payload = {
        "content": content,
        "allowed_mentions": {
            "parse": []
        }
    }

    max_attempts = 3

    for attempt in range(max_attempts):
        try:
            response = requests.post(
                webhook_url,
                params={"wait": "true"},
                json=payload,
                timeout=30,
                allow_redirects=False
            )
        except requests.RequestException:
            raise RuntimeError(
                "Discord connection failed."
            ) from None

        if response.status_code in (200, 204):
            print("Discord message sent successfully.")
            return

        if response.status_code == 429:
            if attempt == max_attempts - 1:
                break

            try:
                retry_after = float(response.json().get("retry_after", 5))
            except (ValueError, TypeError, AttributeError):
                raise WebhookRejected("Invalid rate limit response.") from None

            if not math.isfinite(retry_after) or retry_after > 60:
                raise WebhookRejected("Rate limit wait is too long.")

            time.sleep(max(retry_after, 1))
            continue

        if 400 <= response.status_code < 500 and response.status_code != 408:
            raise WebhookRejected(f"Discord API error: HTTP {response.status_code}")

        raise RuntimeError(
            f"Discord API error: HTTP {response.status_code}"
        )

    raise WebhookRejected("Discord rate limit exceeded.")


if __name__ == "__main__":
    message = (
        "# arXiv Daily Mathematics Report\n\n"
        "Discordへのテスト送信に成功しました。\n\n"
        "1. GitHub Actions: OK\n"
        "2. Python: OK\n"
        "3. Discord Webhook: OK\n\n"
        "今後、このチャンネルに数学論文の"
        "ダイジェストを配信します。"
    )

    send_message(message)
