from core.adapters.local_json_settings_adapter import LocalJSONSettingsAdapter
import uvicorn
import webbrowser
import socketio
import asyncio
import time
from fastapi import FastAPI
from contextlib import asynccontextmanager
from threading import Thread

# Domain & Adapters
from core.adapters.firebase_adapter import FirebaseAdapter
from core.adapters.system_network_adapter import SystemNetworkAdapter
from core.use_cases.system_orchestrator import SystemOrchestrator
from core.adapters.structured_logger_adapter import StructuredLoggerAdapter

# Routers
from core.infrastructure.routers import api_router, ui_router, plugin_router, system_check_router
from core.log_hub import get_log_router

# 1. Initialize Adapters
db_adapter = FirebaseAdapter()
settings_adapter = LocalJSONSettingsAdapter()
network_adapter = SystemNetworkAdapter()
root_logger = StructuredLoggerAdapter()
sio = socketio.AsyncServer(async_mode='asgi', cors_allowed_origins='*')  # ADD
root_logger.info("System initializing composition root lifecycle sequence...")

# 2. Build the Orchestrator
orchestrator = SystemOrchestrator(
    db_adapter=db_adapter, 
    settings_adapter=settings_adapter,
    network_adapter=network_adapter,
    root_logger=root_logger
)

def open_browser():
    time.sleep(1.0)
    webbrowser.open("http://127.0.0.1:8000/") 

# 3. Lifespan Management
@asynccontextmanager
async def lifespan(app: FastAPI):
    print("[Lifespan] Starting Web Server...")
    # Inject orchestrator into the app state so routers can access it
    app.state.orchestrator = orchestrator
    app.state.sio = sio

    Thread(target=open_browser, daemon=True).start()
    # System check runs by itself ~45 s after every boot (dashboard shows it)
    auto_check = asyncio.create_task(system_check_router.auto_check_loop(app))

    yield 
    print("[Lifespan] Shutting down Web Server...")
    auto_check.cancel()
    await orchestrator.shutdown_system()

# 4. FastAPI Setup
app = FastAPI(title="TrueVAR Core", lifespan=lifespan)

# Mount separated routes
app.include_router(ui_router.router)
app.include_router(api_router.router)
app.include_router(plugin_router.router)
app.include_router(system_check_router.router)   # /api/system/check
app.include_router(get_log_router())   # dashboard log console (/api/system/logs)

combined_app = socketio.ASGIApp(sio, other_asgi_app=app)

if __name__ == "__main__":
    uvicorn.run(combined_app, host="0.0.0.0", port=8000)