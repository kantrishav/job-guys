# JobGuys.ai - Bot Server

Backend automation server for JobGuys.ai. Runs Playwright to auto-fill and submit job applications.

## Deploy to Render

1. Push this repo to GitHub
2. Go to [render.com](https://render.com) → New → Web Service
3. Connect your GitHub repo
4. Render will auto-detect the Dockerfile
5. Click Deploy

## Local Development

```bash
pip install -r requirements.txt
playwright install chromium
python app.py
```

Server runs at `http://localhost:8080`

## Environment Variables

- `PORT` - Server port (default: 8080, Render sets this automatically)

## API Endpoints

- `POST /api/start` - Start a job application (form data: job_url, resume file)
- `GET /api/stream/<sid>` - SSE stream of bot logs
- `POST /api/stop/<sid>` - Stop a running bot
