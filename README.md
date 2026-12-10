# Byte City — Mission 01 API

Submission for the **Byte City AI Hackathon** (RUET CSE Fest 2K27), Mission 01: Online Preliminary.

> _Problem summary: to be filled in after the problem statement is released._

## Live Deployment

- **Base URL:** _TBD_
- **Health check:** `GET /health` → `200 {"status": "ok"}`

## Tech Stack

- **Language:** Python 3.12
- **Framework:** FastAPI + Uvicorn
- **Database:** _TBD_
- **Hosting:** Railway

## Setup & Run Locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn backend.main:app --reload --port 8000
```

The API is then available at `http://localhost:8000` and interactive docs at `http://localhost:8000/docs`.

## API Endpoints

_TBD: documented from the problem specification._

## Testing

```bash
pytest
```

## AI Tools Used

- **Claude Code** (Anthropic, Claude Opus 5.5): used as an AI coding assistant for implementation, tests and documentation. All team members have reviewed and can explain the submitted code.

## Credits

Open-source libraries used:

- [FastAPI](https://fastapi.tiangolo.com/) (MIT)
- [Uvicorn](https://www.uvicorn.org/) (BSD-3-Clause)
- [Pydantic](https://docs.pydantic.dev/) (MIT)

## Team

_TBD_
