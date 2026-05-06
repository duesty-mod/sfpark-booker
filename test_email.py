"""
Quick smoke test for SES email delivery.
Usage:  uv run python test_email.py
"""
import logging
import os

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

SES_FROM = "servers@moderation.co"
SES_TO = "duesty@gmail.com"
SES_REGION = os.getenv("AWS_SES_REGION", "us-west-1")


def main() -> None:
    client = boto3.client(
        "ses",
        region_name=SES_REGION,
        aws_access_key_id=os.environ["AWS_SES_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["AWS_SES_SECRET_ACCESS_KEY"],
    )

    log.info("Sending test email from %s → %s via SES (%s) …", SES_FROM, SES_TO, SES_REGION)
    try:
        resp = client.send_email(
            Source=SES_FROM,
            Destination={"ToAddresses": [SES_TO]},
            Message={
                "Subject": {"Data": "[SF Parks] SES test email", "Charset": "UTF-8"},
                "Body": {
                    "Text": {
                        "Data": "If you received this, SES delivery is working correctly.",
                        "Charset": "UTF-8",
                    }
                },
            },
        )
        log.info("Success! MessageId: %s", resp["MessageId"])
    except (BotoCoreError, ClientError) as exc:
        log.error("SES call failed: %s", exc)


if __name__ == "__main__":
    main()
