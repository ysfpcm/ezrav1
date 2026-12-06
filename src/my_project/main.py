import os

from dotenv import load_dotenv
from flask import Flask

from .webhook import webhook_bp

load_dotenv()


def create_app():
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

    # Configure API keys
    app.config["OPENAI_API_KEY"] = os.getenv("OPENAI_API_KEY")
    app.config["TELNYX_API_KEY"] = os.getenv("TELNYX_API_KEY")
    app.config["TELNYX_SENDER_ID"] = os.getenv("TELNYX_SENDER_ID")
    app.config["TELNYX_PHONE_NUMBER"] = os.getenv("TELNYX_PHONE_NUMBER")

    app.register_blueprint(webhook_bp)
    return app


def run_app():
    app = create_app()
    app.run(debug=False, port=int(os.getenv("PORT", "5001")))


if __name__ == "__main__":
    run_app()
