from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from jhalmo.assets.router import router as assets_router
from jhalmo.auth.router import router as auth_router
from jhalmo.cast.router import router as cast_router
from jhalmo.config import settings
from jhalmo.credits.router import router as credits_router
from jhalmo.projects.router import router as projects_router
from jhalmo.render.router import router as render_router
from jhalmo.script.router import router as script_router
from jhalmo.shots.router import router as shots_router

app = FastAPI(
    title="Jhalmo API",
    # Anonymous callers can otherwise enumerate every endpoint and schema.
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url="/redoc" if settings.docs_enabled else None,
    openapi_url="/openapi.json" if settings.docs_enabled else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(credits_router)
app.include_router(assets_router)
app.include_router(projects_router)
# Same prefix as projects_router (/projects/{project_id}), but path parameters do not
# match across "/" so the two never collide. Mounted after projects_router
# anyway, so /projects/{project_id} keeps resolving to the projects detail route
# first if that ever stops being true.
app.include_router(script_router)
# Same prefix again (/projects/{project_id}); see the note above.
app.include_router(cast_router)
app.include_router(shots_router)
# Same prefix again (/projects/{project_id}); see the note above.
app.include_router(render_router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
