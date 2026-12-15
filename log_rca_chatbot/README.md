# LogRCA AI

Standalone router log & pytest root-cause analysis chatbot powered by Gemini.

## Setup

1. Copy `.env.example` to `.env` and set your `GEMINI_API_KEY`.
2. Start the server:
   ```bash
   python3 log_rca_chatbot/server.py
   ```
3. Open `http://127.0.0.1:8765` in your browser, paste or upload your router logs (`reports/logs/*.log`) and pytest report, and click **Analyze Root Cause**.
