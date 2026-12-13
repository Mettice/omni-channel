---
description: Deploy Omni AI instance to a client
---

# Deploy Omni AI Workflow

Follow these steps to deploy a new instance of Omni AI for a client.

1. Ensure prerequisites (Supabase, Retell, OpenAI keys) are ready.
2. Clone this repository and create a new environment.
3. Configure the `.env` file based on `client-config-template.env`.
4. Run database migrations:
   - Apply `migrations/001` to `006` to Supabase, in order (see the README).
5. Optional: create a Slack incoming webhook and set `SLACK_WEBHOOK_URL`.
6. Deploy backend to Railway.
   - Set all environment variables defined in `.env`.
   - Set start command to `python run.py`.
7. Deploy frontend to Vercel/Netlify.
   - Ensure `API_BASE` in `demo.html` is updated to the Railway URL.
8. Verify deployment by checking `https://[railway-app]/health`.
