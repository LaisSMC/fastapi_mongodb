from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.routers import consulta, fotos

app = FastAPI(
    title="API de Visão Computacional e Consulta",
    docs_url="/api/consulta/docs",
    openapi_url="/api/consulta/openapi.json",
)

app.include_router(fotos.router)
app.include_router(consulta.router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/consulta/health")
def health():
    return {"status": "ok"}