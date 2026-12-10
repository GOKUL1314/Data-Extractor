"""Single unified Uvicorn entry point for the Event Extractor & Enricher application."""

import uvicorn

from app.config import HOST, PORT

if __name__ == "__main__":
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False)
