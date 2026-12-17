"""Local stdio entry point. CAD is imported only for a deliberately selected live trial."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from functools import cache
from pathlib import Path

from mcp import types
from mcp.server.fastmcp import FastMCP

from . import __version__
from .common import CadError
from .navigator import Navigator, command_card
from .tool_registry import operations


def _response(call, mode, *args, **kwargs) -> types.CallToolResult:
    try:
        result = dict(call(*args, **kwargs))
    except CadError as exc:
        return _error(exc.as_dict(), mode)
    except (OSError, ValueError) as exc:
        return _error({"status": "operation_failed", "message": str(exc)}, mode)
    result["mode"] = mode
    if result.get("status") == "ui_required" and isinstance(result.get("step"), dict):
        step = result["step"]
        card = command_card(step.get("command"))
        if card:
            result["step"] = {**step, "command_name": card["command"], "verification_hint": card["verify"],
                              "documentation": card["source"]}
    content = []
    preview = result.get("preview")
    if isinstance(preview, dict) and preview.get("data"):
        preview = dict(preview)
        data = preview.pop("data")
        content.append(types.ImageContent(type="image", mimeType=preview["mime_type"], data=data))
        result["preview"] = {**preview, "attached": True}
    content.insert(0, types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False)))
    return types.CallToolResult(content=content, structuredContent=result)


def _error(result, mode):
    result = {**result, "mode": mode}
    return types.CallToolResult(isError=True, structuredContent=result,
                                content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))])


def build_server(workflow, backend, navigator: Navigator):
    from .command_guide import CommandGuide
    guide = CommandGuide(workflow, navigator.archives)

    @cache
    def ui_commands():
        from .ui_commands import CommandSession
        return CommandSession(workflow, guide.catalog)

    @cache
    def background_commands():
        from .background_commands import BackgroundCommands
        return BackgroundCommands(workflow, guide)

    def navigate(task, version, limit):
        result = navigator.search(task, version, limit)
        for card in result["cards"]:
            if card["stage"] == "navigator_only" and card["operation"] in operations():
                route = guide.query("describe", tool_id=card["operation"])["execution"][0]
                card.update(stage="typed", execution=route)
        if len(task.strip()) <= 300 and any(character.isalnum() for character in task):
            try:
                matches = guide.query("search", query=task, limit=limit)
            except CadError as exc:
                if exc.code != "invalid_query":
                    raise
            else:
                result["commands"] = matches["items"]
                result["typed_matches"] = matches["typed_matches"]
        result["command_lookup"] = "cad_commands"
        return result

    server = FastMCP("kompas-mcp-v24", log_level="WARNING", instructions=(
        "Команды и параметры установленного КОМПАС-3D v24 доступны в cad_commands. "
        "Для фонового вызова команды в адресованном CDW используйте cad_command. Для группы связанных "
        "построений используйте cad_plan и cad_apply. Проверьте размещение через cad_layout и PNG. "
        "В offline все объекты, измерения и изображения искусственные. "
        "До записи проверьте план и его revision. При ui_required прочтите step, используйте интерфейс "
        "только для указанного документа, затем верните наблюдения повторно выбранного объекта. "
        "Для partial, conflict или unknown сначала прочитайте фактическое состояние."))
    # FastMCP 1.x otherwise advertises the Python SDK's own version at initialize.
    server._mcp_server.version = __version__
    mode = backend.mode

    if mode == "shared":
        @server.tool()
        def cad_activity() -> types.CallToolResult:
            """Показать файл, текущую операцию, паузу, владельца окна и разрешение на API-правку.
            edit_target обозначает выбранное подключение, edit_session содержит действующее разрешение панели."""
            return _response(workflow.control.status, mode)

    @server.tool()
    def cad_commands(action: str, query: str | None = None, tool_id: str | None = None,
                     section: str | None = None, offset: int = 0, limit: int = 20,
                     kind: str | None = None) -> types.CallToolResult:
        """Найти инструмент КОМПАСа, параметры панели, условия, способ построения и источники v24.
        actions: sections, list, search, describe, help, stats. section принимает раздел справки или mcp.
        kind: command, application_command, panel, article. В describe передайте tool_id из поиска
        или имя операции (например remote_element). execution содержит доступные маршруты,
        имена полей MCP и пример operations. Для полного текста статьи или всех параметров
        используйте help с официальным tool_id и query=text, parameters или related. Листайте по next_offset. Начальный offset=0, limit от 1 до 50."""
        return _response(guide.query, mode, action, query, tool_id, section, offset, limit, kind=kind)

    @server.tool()
    def cad_navigate(task: str, version: int = 24, limit: int = 5) -> types.CallToolResult:
        """Найти в каталоге v24 штатную команду, параметры и признаки правильного результата."""
        return _response(navigate, mode, task, version, limit)

    @server.tool()
    def cad_command(action: str, tool_id: str, document_id: str | None = None, view: str | None = None,
                    parameters: dict | None = None, object_ref: str | None = None, object_id: str | None = None,
                    expected_revision: str | None = None, idempotency_key: str | None = None,
                    operation: str | None = None) -> types.CallToolResult:
        """Выполнить штатную операцию через API в указанном документе без ввода в окно.
        action=plan, create или edit. Используйте tool_id из cad_commands или имя типизированной операции.
        Для create и edit нужны текущая редакция и ключ повтора. view задаёт физический вид, точки в view_mm.
        Для edit используйте фактический object_ref. Параметры и доступные имена полей панели указаны в карточке.
        Если у команды нет подходящего фонового исполнителя, ответ указывает причину до записи."""
        return _response(background_commands().run, mode, action, tool_id, document_id=document_id, view=view,
                         parameters=parameters, object_ref=object_ref, object_id=object_id,
                         expected_revision=expected_revision, idempotency_key=idempotency_key, operation=operation)

    @server.tool()
    def cad_document(action: str, path: str | None = None, document_id: str | None = None,
                     metadata: dict | None = None) -> types.CallToolResult:
        """Создать (create), открыть (open), повторно привязать (reopen) или осмотреть (status) документ.
        В offline путь имеет расширение .cad24.json. Для нового CDW передайте metadata=blank_metadata
        из ответа open/status эталона: формат и штамп листа, обычные виды с origin/scale/angle_deg.
        В metadata.views native_view выбирает уже существующий вид. Для создания именованного вида
        опустите native_view. metadata.layout принимает sheets[0].layout. Геометрия строится отдельно.
        Ограничения на использование API передаются в metadata.policy до открытия.
        В режиме shared действие attach по полному пути выбирает уже открытый общий чертёж.
        В панели владелец может выбрать «Разрешить на сеанс» для этого CDW или передать одну группу.
        edit_access.allowed показывает, разрешены ли следующие API-правки в этом подключении.
        После потери нативного сеанса recover с прежним document_id открывает отдельную рабочую копию
        последней сохранённой редакции. Для продолжения используйте её document_id, plan_id, revision и новый ключ.
        В режиме inspect действие saved читает из сохранённого файла хеш, миниатюру и по
        metadata.region.bounds записи отрезков листа без COM. Для пассивного open указываются
        путь к снимку и абсолютный metadata.read_existing_saved открытого документа."""
        if action == "saved":
            if mode != "inspect" or not path:
                return _error({"status":"invalid_action", "message":"Нужны режим inspect и путь к копии CDW."}, mode)
            from .saved_preview import read_saved
            return _response(read_saved, mode, backend.workspace, path, (metadata or {}).get("region"))
        return _response(workflow.document, mode, action=action, path=path,
                         document_id=document_id, metadata=metadata)

    @server.tool()
    def cad_plan(document_id: str, payload: dict, policy: dict | None = None,
                 summary: bool = False) -> types.CallToolResult:
        """Нормализовать участок без построения. payload содержит view, frame, operations и checks.
        Для записи поддерживается чертёж с одним подтверждённым листом, sheet=1.
        Вернуть plan_id, revision, способы записи и доказательства по каждому свойству.
        summary=true возвращает количество операций, статус и проблемы крупного плана."""
        return _response(workflow.plan, mode, document_id, payload, policy, summary=summary)

    @server.tool()
    def cad_apply(document_id: str, plan_id: str, expected_revision: str, idempotency_key: str,
                  group: str = "default", batch: bool = False) -> types.CallToolResult:
        """Выполнить группу по редакции документа. При повторе передайте исходные аргументы.
        batch=true строит новые независимые примитивы через API в скрытом документе shared.
        Группа проверяется общим повторным чтением геометрии. Ответ содержит статус и ссылку
        каждого объекта. Полные измерения доступны в cad_inspect."""
        return _response(workflow.apply, mode, document_id, plan_id, expected_revision, idempotency_key, group,
                         batch=batch)

    @server.tool()
    def cad_edit(document_id: str, object_ref: str, operation: str, parameters: dict,
                 expected_revision: str, idempotency_key: str) -> types.CallToolResult:
        """Изменить параметры одного существующего штатного объекта по ссылке из cad_inspect.
        Для операции со свойством execution.edit задайте только изменяемые поля в view_mm.
        Используйте редакцию из последнего чтения и сохраните ключ для повтора запроса."""
        return _response(workflow.edit, mode, document_id, object_ref, operation, parameters,
                         expected_revision, idempotency_key)

    @server.tool()
    def cad_layout(document_id: str, object_refs: list[str], expected_revision: str | None = None,
                   clearance_mm: float = 2.0, max_neighbors: int = 25) -> types.CallToolResult:
        """Измерить реальные габариты объектов на листе и получить области для увеличения через cad_inspect.
        По каждому object_ref из инвентаря показать соседей в пределах зазора. Пересечение габаритных
        прямоугольников даёт участок для визуальной проверки текста, контура и полки."""
        return _response(workflow.layout, mode, document_id=document_id, object_refs=object_refs,
                         expected_revision=expected_revision, clearance_mm=clearance_mm, max_neighbors=max_neighbors)

    @server.tool()
    def cad_ui_command(action: str, tool_id: str | None = None, document_id: str | None = None,
                       path: str | None = None, parameters: dict | None = None, operation_id: str | None = None,
                       resume_token: str | None = None, approval_token: str | None = None, receipt: dict | None = None,
                       expected_revision: str | None = None, expect: dict | None = None) -> types.CallToolResult:
        """Подготовить и проверить работу через штатную панель команды КОМПАСа.
        prepare выбирает tool_id из cad_commands и выдаёт шаг для интерфейса в выбранном документе.
        status, complete, cancel адресуются operation_id. В shared используйте видимый целевой документ.
        expect допускает effect, native_type и properties. Для changed и removed укажите также
        expect.object_ref из cad_inspect, чтобы проверить изменение конкретного объекта."""
        return _response(ui_commands().command, mode, action, tool_id=tool_id, document_id=document_id,
                         path=path, parameters=parameters, operation_id=operation_id, resume_token=resume_token,
                         approval_token=approval_token, receipt=receipt, expected_revision=expected_revision,
                         expect=expect)

    @server.tool()
    def cad_resume(token: str, receipt: dict) -> types.CallToolResult:
        """Передать результат одного UI-шага. Указать document_id, instance, view, object_ref,
        phase=post_selection и observations с property, observed, channel, evidence_ref.
        Для повторно выбранного поля UI передать reselected, field и шаг отображения precision.
        Указывайте units в мм (mm) или градусах (deg) согласно свойству и редакцию, к которой относится чтение."""
        resume = ui_commands().resume if token.startswith("ui-command:") else workflow.resume
        return _response(resume, mode, token, receipt)

    @server.tool()
    def cad_inspect(document_id: str, targets: list[str] | None = None,
                    region: dict | None = None, annotation_expect: dict | None = None,
                    summary: bool = False) -> types.CallToolResult:
        """Повторно прочитать объекты. region={view, bounds:[xmin,ymin,xmax,ymax]} задаёт участок вида в мм.
        summary=true выдаёт scope_index по видам и типам со ссылками для следующего вызова с targets.
        unobserved_refs относится ко всему документу. selection_complete относится к выбранному участку.
        annotation_summary считает штатные размеры, стрелки-выноски без полки, стрелки взгляда и шрифты надписей в выборке.
        annotation_expect c dimensions (вид: количество), shelfless_arrow_leaders, view_arrows, drawing_texts,
        tolerances, datum_bases, macros, text_font={font_name,italic} сверяет полученные объекты с заданием и возвращает annotation_check.
        Добавьте region.quality="native" для PNG области в исходном разрешении экспорта КОМПАСа.
        При region.fallback="document_content" мост может вернуть весь нативный рисунок без координатной привязки.
        При наличии изображения оно приходит отдельным блоком MCP вместе с обозначением источника."""
        return _response(workflow.inspect, mode, document_id, targets, region, annotation_expect, summary=summary)

    @server.tool()
    def cad_checkpoint(document_id: str, destination: str, expected_revision: str) -> types.CallToolResult:
        """Сохранить отдельный файл и манифест для известной редакции. Требуется новое имя.
        scope_complete и warnings показывают, удалось ли прочитать геометрию всех перечисленных объектов."""
        return _response(workflow.checkpoint, mode, document_id, destination, expected_revision)

    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="Локальный MCP для двумерных чертежей КОМПАС-3D v24")
    parser.add_argument("--backend", choices=("offline", "inspect", "kompas", "shared"), default="offline")
    parser.add_argument("--trial", action="store_true", help="Разрешить отложенное испытание нативного адаптера.")
    parser.add_argument("--workspace", type=Path, help="Папка для файлов экземпляра.")
    parser.add_argument("--state-dir", type=Path, help="Папка локального журнала и идентификаторов.")
    parser.add_argument("--private", action="store_true",
                        help="Для shared разрешить только новый скрытый сеанс КОМПАСа. Отказаться при занятом CAD.")
    parser.add_argument("--panel", action="store_true", help="Показать отдельную панель совместной работы.")
    parser.add_argument("--help-archive", type=Path, action="append", default=[],
                        help="Явно выбранный ZIP справки v24. Можно указать несколько.")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if args.private and args.backend != "shared":
        parser.error("--private доступен только с --backend shared.")
    if args.panel and (args.backend != "shared" or os.name != "nt"):
        parser.error("--panel доступна в совместном режиме Windows.")
    if args.backend == "kompas" and (not args.trial or args.workspace is None):
        parser.error("Для испытания v24 нужны --trial и явно указанная --workspace.")
    if args.backend in ("inspect", "shared") and args.workspace is None:
        parser.error("Для нативной работы укажите --workspace.")
    state_root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "KompasMcpV24"
    state = (args.state_dir or (state_root / args.backend / "state")).expanduser().resolve()
    workspace = (args.workspace or (state_root / "offline" / "drawings")).expanduser().resolve()
    if args.backend == "kompas":
        from .native import NativeBackend
        backend = NativeBackend(workspace, trial=True)
    elif args.backend == "shared":
        from .native_shared import SharedBackend
        backend = SharedBackend(workspace, trial=True, private=args.private)
    elif args.backend == "inspect":
        from .native_inspection import InspectionBackend
        backend = InspectionBackend(workspace)
    else:
        from .simulator import SimulatorBackend
        backend = SimulatorBackend(workspace)
    from .workflow import Workflow
    engine = None
    try:
        coordination = state_root / "shared" / "coordination" if args.backend == "shared" else None
        engine = Workflow(state, backend, coordination=coordination)
        if args.panel:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            subprocess.Popen([str(pythonw), "-m", "kompas_mcp24.control_panel", "--state-dir", str(state)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        build_server(engine, backend, Navigator(args.help_archive)).run(transport="stdio")
    finally:
        try:
            backend.close()
        finally:
            if engine is not None and engine.control is not None:
                engine.control.end_session()


if __name__ == "__main__":
    main()
