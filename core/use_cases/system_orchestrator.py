import asyncio
from datetime import datetime, time, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from core.domain.entities import SystemStatus, Tournament
from core.event_bus import EventBus
from core.use_cases.settings_manager import SettingsManager
from plugins.base_plugin import PluginState
from plugins.plugin_registry import PluginRegistry

# NOTE: no plugin (GStreamer, IVR, ...) and no PluginFactory is imported at
# module level: they pull in Linux-only dependencies (gi, xrandr, ...). The
# orchestrator is used as a library by apps that run only a few plugins
# (e.g. TrueVAR-TOO on Windows), so those imports happen where they're used.


def default_stack_builder(tournament: Tournament) -> list:
    """The full TrueVAR case stack (Linux): PluginFactory decides."""
    from core.use_cases.plugin_factory import PluginFactory
    return PluginFactory.build_stack(
        tournament.sport,
        tournament.discipline,
        tournament.settings["provider"],
        tournament.settings["mode"],
        tournament.settings["isStream"],
        tournament.isRegistrationOpen,
    )


# The calendar day a case lives in, for "scheduled for today" / "chosen
# today". Tournament times are stored in UTC; a 00:30 local start must
# still count as that local day.
VENUE_TZ = ZoneInfo("Europe/Bratislava")


class SystemOrchestrator:
    def __init__(self, db_adapter, settings_adapter, network_adapter, root_logger,
                 stack_builder: Optional[Callable[[Tournament], list]] = None):
        """stack_builder(tournament) -> plugin classes to boot for it. Defaults
        to the full case stack (PluginFactory); an app embedding the core
        passes its own (and may raise ValueError for unsupported tournaments)."""
        self.stack_builder = stack_builder or default_stack_builder
        self.db_adapter = db_adapter
        self.settings_adapter = settings_adapter
        self.network_adapter = network_adapter
        self.root_logger = root_logger

        self.active_plugins: dict[str, "BasePlugin"] = {}
        self.failed_plugins: dict[str, dict] = {}
        self._booted: bool = False
        self._shared_context: Optional[dict] = None
        self._license_key: Optional[str] = None

        # Tracks which Starlette Route objects each plugin added to the app
        # (settings router + custom router combined), keyed by instance.name,
        # so they can be removed on stop/detach instead of accumulating as
        # dead, stale-instance-bound routes that keep matching requests.
        self._plugin_routes: dict[str, list] = {}

        # Guards boot_tournament / boot_offline / reset so two overlapping
        # requests (e.g. a double-click, or a stale tab retrying) can't
        # interleave and corrupt _shared_context / active_plugins.
        self._boot_lock = asyncio.Lock()
        # Preflight reads AND clears the case binding in the DB: concurrent runs
        # (several clicks on "Connect", page reloads) must not interleave.
        self._preflight_lock = asyncio.Lock()

        self.system_status = SystemStatus()
        self.settings_manager = SettingsManager(self.settings_adapter)
        self.event_bus = EventBus(logger=root_logger)

    @property
    def is_booted(self) -> bool:
        return self._booted

    async def run_preflight_async(self, device_license_key: str) -> dict:
        async with self._preflight_lock:
            return await self._run_preflight(device_license_key)

    async def _run_preflight(self, device_license_key: str) -> dict:
        """Result "network": False means the licence could NOT be checked (no
        internet, or the database did not answer) — never that it is invalid.
        The API answers that with 503 so the dashboard keeps the saved key and
        waits, instead of discarding the key / previous session (it used to run
        ~2 s after power-on, before the network was up, and get a 401)."""
        self.root_logger.info("Running preflight checks...")
        self.system_status.is_licensed = False

        # blocking (TCP connects + ping): keep it off the event loop
        self.system_status.network_alive = await asyncio.to_thread(self.network_adapter.ping_internet)
        if not self.system_status.network_alive:
            self.root_logger.warning("Preflight: no internet connection — licence not checked.")

        case_data = None
        scheduled_tournament_id = None
        self._license_key = device_license_key

        if self.system_status.network_alive:
            try:
                case_data = await self.db_adapter.fetch_case(device_license_key)
                self.system_status.is_licensed = case_data is not None

                if self.system_status.is_licensed:
                    self.system_status.active_tournaments = await self.db_adapter.fetch_today_tournaments()
                    self.root_logger.info(
                        f"Fetched {len(self.system_status.active_tournaments)} tournaments."
                    )
                    case_data = await self._validate_case_binding(device_license_key, case_data)
                    scheduled = await self._apply_schedule(device_license_key, case_data)
                    scheduled_tournament_id = scheduled.id if scheduled else None
                else:
                    self.root_logger.warning("License key invalid or missing. Booting offline mode.")

            except Exception as e:
                self.root_logger.error("Database connection failed", exception=e)
                self.system_status.network_alive = False

        return {
            "network": self.system_status.network_alive,
            "licensed": self.system_status.is_licensed,
            "tournaments": [t.model_dump() for t in self.system_status.active_tournaments],
            "case": case_data,
            # Set when the case should open this tournament by itself and go
            # straight to COURT SELECTION (no court is known yet). None when
            # there's nothing scheduled today, more than one tournament is,
            # or a tournament chosen on the case today takes precedence —
            # then "case" carries that binding (tournamentId + courtId) as
            # before.
            "scheduledTournamentId": scheduled_tournament_id,
        }

    async def _validate_case_binding(self, license_key: str, case_data: dict) -> dict:
        tournament_id = case_data.get("tournamentId") if case_data else None
        if not tournament_id:
            return case_data

        try:
            tournament = await self.db_adapter.fetch_tournament_by_id(tournament_id)
        except Exception as e:
            self.root_logger.error("Failed to verify bound tournament", exception=e)
            tournament = None

        stale = tournament is None or not self._is_tournament_current(tournament)

        if stale:
            reason = "missing" if tournament is None else "stale (dateTime in the past)"
            self.root_logger.warning(
                f"Case bound to {reason} tournament {tournament_id} — clearing binding."
            )
            try:
                await self.db_adapter.clear_case_binding(license_key)
            except Exception as e:
                self.root_logger.error("Failed to clear stale case binding", exception=e)

            case_data.pop("tournamentId", None)
            case_data.pop("courtId", None)

        return case_data

    # ------------------------------------------------------------------ scheduling

    @staticmethod
    def _venue_date(value) -> Optional["datetime.date"]:
        """datetime or ISO string → calendar date in VENUE_TZ (naive = UTC)."""
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(VENUE_TZ).date()

    async def _apply_schedule(self, license_key: str, case_data: Optional[dict]) -> Optional[Tournament]:
        """Decides between a tournament chosen on the case and today's schedule.

          1. A tournament chosen on the case TODAY wins — it's reopened as
             before (case_data keeps its tournamentId/courtId).
          2. Otherwise, if exactly ONE tournament is scheduled for this case
             today, that one is returned: the frontend opens it and goes to
             court selection. An older choice (from a previous day) is
             cleared first, unless it IS that scheduled tournament.
          3. Nothing scheduled today, or several (ambiguous) → no auto-pick;
             everything behaves exactly as before scheduling existed.

        Picking a court afterwards calls update_case_binding, which stamps
        tournamentChosenAt — so from then on rule 1 applies for the day.
        """
        if not case_data:
            return None
        try:
            scheduled = await self.db_adapter.fetch_scheduled_tournaments(license_key)
        except Exception as e:
            self.root_logger.error("Failed to read the case's schedule", exception=e)
            return None

        today = datetime.now(VENUE_TZ).date()
        todays = [t for t in scheduled if self._venue_date(getattr(t, "dateTime", None)) == today]
        if not todays:
            return None

        bound_id = case_data.get("tournamentId")
        if bound_id:
            chosen_today = self._venue_date(case_data.get("tournamentChosenAt")) == today
            if chosen_today or any(t.id == bound_id for t in todays):
                return None  # today's own choice (or the scheduled tournament itself) stands
            self.root_logger.info(
                f"Case bound to {bound_id} from an earlier day — today's schedule takes over."
            )
            try:
                await self.db_adapter.clear_case_binding(license_key)
            except Exception as e:
                self.root_logger.error("Failed to clear the earlier binding", exception=e)
            for key in ("tournamentId", "courtId", "tournamentChosenAt"):
                case_data.pop(key, None)

        if len(todays) > 1:
            self.root_logger.warning(
                f"Case scheduled for {len(todays)} tournaments today "
                f"({', '.join(t.id for t in todays)}) — not picking one automatically."
            )
            return None

        pick = todays[0]
        if not any(t.id == pick.id for t in self.system_status.active_tournaments):
            self.system_status.active_tournaments.append(pick)
        self.root_logger.info(f"Scheduled for today: {pick.title} ({pick.id}) — opening court selection.")
        return pick

    @staticmethod
    def _is_tournament_current(tournament: Tournament) -> bool:
        tournament_dt = getattr(tournament, "dateTime", None)
        if tournament_dt is None:
            return True

        if tournament_dt.tzinfo is None:
            tournament_dt = tournament_dt.replace(tzinfo=timezone.utc)

        # Midnight in the venue's time zone, not UTC: a tournament starting
        # at 00:30 Bratislava time (23:30 UTC the day before) is still today's.
        start_of_today = datetime.combine(datetime.now(VENUE_TZ).date(), time.min, tzinfo=VENUE_TZ)
        return tournament_dt >= start_of_today

    # ------------------------------------------------------------------ plugin (de)registration

    async def _safe_load_plugins(self, fastapi_app, plugins_to_load: list, shared_context: dict):
        for plugin_class in plugins_to_load:
            class_name = plugin_class.__name__
            routes_before = list(fastapi_app.router.routes)
            try:
                plugin_logger = self.root_logger.bind(plugin=plugin_class.__name__.lower())
                instance = plugin_class(core_context=shared_context, logger=plugin_logger)

                self.settings_manager.register_plugin(
                    plugin_name=instance.name,
                    schema=instance.settings_schema,
                    callback=instance.on_settings_changed,
                )

                try:
                    from core.infrastructure.routers.settings_router_factory import (
                        create_plugin_settings_router,
                    )
                    settings_router = create_plugin_settings_router(
                        instance.name, self.settings_manager
                    )
                    if settings_router:
                        fastapi_app.include_router(settings_router)
                except Exception as e:
                    self.root_logger.warning(
                        f"Skipping settings UI router for {instance.name}", error=str(e)
                    )

                custom_router = instance.get_router()
                if custom_router:
                    fastapi_app.include_router(custom_router)

                # Record exactly which Route objects this plugin added (settings
                # router + custom router together) so they can be cleanly
                # unregistered later instead of lingering as dead, stale-closure
                # routes that still win the match against newer ones.
                self._plugin_routes[instance.name] = [
                    r for r in fastapi_app.router.routes if r not in routes_before
                ]

                instance.set_status(PluginState.STARTING)
                await instance.start()
                if instance.get_status().state in (PluginState.IDLE, PluginState.STARTING):
                    instance.set_status(PluginState.ACTIVE)

                self.active_plugins[instance.name] = instance
                self.failed_plugins.pop(class_name, None)
                self.root_logger.info(f"Loaded Plugin: {instance.name}")

            except Exception as e:
                self.root_logger.error(
                    f"FATAL: Failed to load plugin {plugin_class.__name__}", exception=str(e)
                )
                self.failed_plugins[class_name] = {
                    "class_name": class_name,
                    "namespace": getattr(plugin_class, "namespace", "uncategorized"),
                    "error": str(e),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }

    def _remove_plugin_routes(self, fastapi_app, plugin_name: str) -> None:
        routes = self._plugin_routes.pop(plugin_name, None)
        if not routes or fastapi_app is None:
            return
        fastapi_app.router.routes = [
            r for r in fastapi_app.router.routes if r not in routes
        ]

    async def _stop_and_clear(self, fastapi_app) -> None:
        """
        Stops every active plugin, unregisters its HTTP routes from the live
        FastAPI app, and clears local bookkeeping. Does NOT touch
        system_status, DB bindings, or the license key — callers decide that.
        Safe to call with an empty active_plugins set.
        """
        tasks = []
        for plugin in self.active_plugins.values():
            self.root_logger.info(f"Preparing shutdown for plugin: {plugin.name}")
            tasks.append(plugin.stop())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        for plugin_name in list(self._plugin_routes.keys()):
            self._remove_plugin_routes(fastapi_app, plugin_name)

        self.active_plugins.clear()
        self.failed_plugins.clear()
        self._booted = False

    # ------------------------------------------------------------------ boot

    async def boot_tournament(
        self, fastapi_app, tournament_id: str, court_id: str = None, license_key: str = None
    ):
        async with self._boot_lock:
            tournament: Tournament = next(
                (t for t in self.system_status.active_tournaments if t.id == tournament_id), None
            )

            if not tournament:
                tournament = await self.db_adapter.fetch_tournament_by_id(tournament_id)
                if tournament:
                    self.system_status.active_tournaments.append(tournament)

            if tournament and not self._is_tournament_current(tournament):
                self.root_logger.warning(f"Tournament {tournament_id} is stale — treating as not found.")
                tournament = None

            if not tournament:
                if license_key:
                    try:
                        await self.db_adapter.clear_case_binding(license_key)
                        self.root_logger.info(f"Cleared stale/missing binding for license {license_key}.")
                    except Exception as e:
                        self.root_logger.error("Failed to clear stale case binding", exception=e)
                self.root_logger.error(f"Cannot boot — tournament {tournament_id} not found or stale.")
                raise ValueError("Tournament not found or stale")

            # Only tear down the previous session once we know the new one is
            # valid — a bad request shouldn't kill a working court.
            if self.is_booted:
                self.root_logger.info(
                    "Re-boot requested while already booted — tearing down previous session first."
                )
                await self._stop_and_clear(fastapi_app)

            self.system_status.active_tournament_id = tournament.id
            self.system_status.is_offline_mode = False
            self.root_logger.info(f"Booting system for {tournament.title} ({tournament.discipline})")

            plugins_to_load = self.stack_builder(tournament)

            shared_context = {
                "db": self.db_adapter,
                "settings_manager": self.settings_manager,
                "network_adapter": self.network_adapter,
                "tournament": tournament,
                "court_id": court_id,
                "fastapi_app": fastapi_app,
                "sio": fastapi_app.state.sio,
                "event_bus": self.event_bus,
            }
            self._shared_context = shared_context
            if license_key:
                self._license_key = license_key

            await self._safe_load_plugins(fastapi_app, plugins_to_load, shared_context)
            self._booted = True
            self.root_logger.info("Online Tournament fully booted.")

    async def boot_offline(self, fastapi_app):
        async with self._boot_lock:
            if self.is_booted:
                self.root_logger.info(
                    "Re-boot (offline) requested while already booted — tearing down previous session first."
                )
                await self._stop_and_clear(fastapi_app)

            self.system_status.is_offline_mode = True
            self.root_logger.info("Booting system in OFFLINE mode")

            from plugins.core.gstreamer_core.plugin import GStreamerCorePlugin
            from plugins.core.ivr.plugin import IVRPlugin
            plugins_to_load = [GStreamerCorePlugin, IVRPlugin]

            shared_context = {
                "db": self.db_adapter,
                "settings_manager": self.settings_manager,
                "network_adapter": self.network_adapter,
                "tournament": None,
                "court_id": None,
                "fastapi_app": fastapi_app,
                "sio": fastapi_app.state.sio,
                "event_bus": self.event_bus,
            }
            self._shared_context = shared_context

            await self._safe_load_plugins(fastapi_app, plugins_to_load, shared_context)
            self._booted = True
            self.root_logger.info("Offline System fully booted.")

    # ------------------------------------------------------------------ dashboard: dynamic plugin control

    async def restart_plugin(self, plugin_name: str) -> dict:
        instance = self.active_plugins.get(plugin_name)
        if not instance:
            raise ValueError(f"Plugin '{plugin_name}' is not currently attached.")

        # Note: restart reuses the SAME instance (stop() then start() on it),
        # so its routes — captured once at attach time — stay valid. No route
        # re-registration needed here.
        self.root_logger.info(f"Restarting plugin: {plugin_name}")
        instance.set_status(PluginState.STARTING, "Restarting...")
        await instance.stop()
        await instance.start()
        if instance.get_status().state in (PluginState.IDLE, PluginState.STARTING):
            instance.set_status(PluginState.ACTIVE)
        self.root_logger.info(f"Plugin restarted: {plugin_name}")
        return {"name": plugin_name, "status": "restarted"}

    async def detach_plugin(self, plugin_name: str, fastapi_app) -> dict:
        instance = self.active_plugins.get(plugin_name)
        if not instance:
            raise ValueError(f"Plugin '{plugin_name}' is not currently attached.")

        this_class_name = type(instance).__name__
        dependents = [
            p.name for p in self.active_plugins.values()
            if p is not instance and this_class_name in type(p).dependencies
        ]
        if dependents:
            raise ValueError(
                f"Cannot detach '{plugin_name}' — required by: {', '.join(dependents)}"
            )

        del self.active_plugins[plugin_name]
        self.root_logger.info(f"Detaching plugin: {plugin_name}")
        try:
            await instance.stop()
            instance.set_status(PluginState.STOPPED)
        except Exception as e:
            self.root_logger.error(f"Error stopping plugin during detach: {plugin_name}", exception=e)

        self._remove_plugin_routes(fastapi_app, plugin_name)

        self.root_logger.warning(f"Plugin detached: {plugin_name}")
        return {"name": plugin_name, "status": "detached"}

    async def attach_plugin(self, class_name: str, fastapi_app) -> dict:
        if self._shared_context is None:
            raise ValueError("System has not booted yet — nothing to attach a plugin to.")

        plugin_class = PluginRegistry.get(class_name)
        if plugin_class is None:
            raise ValueError(f"Unknown plugin class '{class_name}'.")

        if any(type(p) is plugin_class for p in self.active_plugins.values()):
            raise ValueError(f"An instance of '{class_name}' is already attached.")

        active_class_names = {type(p).__name__ for p in self.active_plugins.values()}
        missing = [d for d in plugin_class.dependencies if d not in active_class_names]
        if missing:
            raise ValueError(
                f"Cannot attach '{class_name}' — missing dependencies: {', '.join(missing)}"
            )

        self.root_logger.info(f"Attaching new plugin: {class_name}")
        await self._safe_load_plugins(fastapi_app, [plugin_class], self._shared_context)

        attached = next((p for p in self.active_plugins.values() if type(p) is plugin_class), None)
        if attached is None:
            raise ValueError(f"Plugin '{class_name}' failed to start — check server logs.")

        return {"name": attached.name, "class_name": class_name, "status": "attached"}

    def _dashboard_controls(self, instance) -> list:
        """Optional plugin hook: get_dashboard_controls() -> [{id, label, type,
        state, endpoint, disabled?, error?}]. Rendered as Quick Controls."""
        getter = getattr(instance, "get_dashboard_controls", None)
        if not callable(getter):
            return []
        try:
            return list(getter() or [])
        except Exception as e:
            self.root_logger.warning(f"Dashboard controls failed for {instance.name}", error=str(e))
            return []

    def get_dashboard_status(self) -> dict:
        active_class_names = {type(p).__name__ for p in self.active_plugins.values()}
        active_classes = set(type(p) for p in self.active_plugins.values())

        loaded = []
        for instance in self.active_plugins.values():
            status = instance.get_status()
            this_class_name = type(instance).__name__
            dependents = [
                p.name for p in self.active_plugins.values()
                if p is not instance and this_class_name in type(p).dependencies
            ]
            loaded.append({
                "name": instance.name,
                "class_name": this_class_name,
                "namespace": type(instance).namespace,
                "requires_internet": instance.requires_internet,
                "status": status.state.value,
                "message": status.message,
                "dependencies": type(instance).dependencies,
                "required_by": dependents,
                "controls": self._dashboard_controls(instance),
            })

        available = []
        for class_name, cls in PluginRegistry.all().items():
            if cls in active_classes:
                continue
            deps = [
                {"class_name": d, "satisfied": d in active_class_names}
                for d in cls.dependencies
            ]
            available.append({
                "class_name": class_name,
                "namespace": cls.namespace,
                "dependencies": deps,
            })

        if self.system_status.is_offline_mode or not self._shared_context or self._shared_context["tournament"] is None:
            tournament_info = {"mode": "offline"}
        else:
            tournament_info = {
                "mode": "online",
                "tournament_id": self._shared_context["tournament"].id,
                "tournament_name": getattr(self._shared_context["tournament"], "title", None),
                "court_id": self._shared_context["court_id"],
            }

        return {
            "tournament": tournament_info,
            "loaded_plugins": loaded,
            "available_plugins": sorted(available, key=lambda p: (p["namespace"], p["class_name"])),
            "failed_plugins": sorted(self.failed_plugins.values(), key=lambda p: p["timestamp"]),
        }

    # ------------------------------------------------------------------ dashboard: back to tournament selection

    async def reset_to_tournament_selection(self) -> dict:
        """
        Undoes the current tournament binding (clears it in the DB) and
        fully tears the running session down so the frontend can send the
        user back to the selection screen.
        """
        async with self._boot_lock:
            if self._license_key:
                try:
                    await self.db_adapter.clear_case_binding(self._license_key)
                    self.root_logger.info(
                        f"Cleared case binding for license {self._license_key} (user requested change)."
                    )
                except Exception as e:
                    self.root_logger.error("Failed to clear case binding on reset", exception=e)

            fastapi_app = self._shared_context.get("fastapi_app") if self._shared_context else None
            await self._stop_and_clear(fastapi_app)

            self.system_status = SystemStatus()
            self._shared_context = None

            self.root_logger.info("System reset — returning to tournament selection.")
            return {"status": "reset"}

    # ------------------------------------------------------------------

    async def shutdown_system(self):
        """Full shutdown, e.g. on app exit. Public entry point used outside
        the boot/reset flow, so it acquires the lock itself."""
        async with self._boot_lock:
            self.root_logger.info("SystemOrchestrator initiating system-wide shutdown sequence...")
            fastapi_app = self._shared_context.get("fastapi_app") if self._shared_context else None
            if not self.active_plugins:
                self.root_logger.info("No active plugins to shut down.")
                self._booted = False
                return
            await self._stop_and_clear(fastapi_app)
            self.root_logger.info("SystemOrchestrator clean shutdown complete.")