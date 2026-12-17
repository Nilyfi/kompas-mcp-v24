"""Passive API7 observation of the exact visible tab on the shared STA."""

import uuid
from pathlib import Path

from .common import CadError, inside
from .native import native_change_stamp
from .native_drawing import reference, sdk_flag
from .native_shared import document_path, file_state


# DocumentTypeEnum in the v24 SDK.
DOCUMENT_TYPES = {
    ".cdw": (1, "drawing"),
    ".frw": (2, "fragment"),
    ".spw": (3, "specification"),
    ".m3d": (4, "part"),
    ".a3d": (5, "assembly"),
    ".kdw": (6, "text"),
}


def _view_identity(view):
    return (int(view.Number), reference(view)) if view is not None else (None, None)


def observe_ui_target(session, path, document_uid=None, binding=None):
    """Keep the tab's COM identity in the STA. No open, activation or save."""
    path = Path(path)
    if not path.is_absolute() or any(":" in segment for segment in path.parts[1:]):
        raise CadError("invalid_path", "Укажите полный путь к уже открытому документу.")
    path = inside(session.workspace, path)
    if path.suffix.casefold() not in DOCUMENT_TYPES:
        raise CadError("unsupported_context", "Расширение документа не сопоставлено с типом из SDK v24.")
    number_type, kind = DOCUMENT_TYPES[path.suffix.casefold()]
    port = session.port
    port.verify()
    known = None
    if document_uid is not None:
        registered = session.docs.get(document_uid)
        if not registered:
            raise CadError("stale_document", "CDW следует подключить через attach в текущем сеансе.")
        known = session.managed(registered["descriptor"])
    documents = session.listed()
    matches = [doc for doc in documents if document_path(doc) == path]
    if len(matches) != 1 or (known and matches[0] != known["doc"]):
        raise CadError("ui_target_inactive", "По указанному пути нужен один видимый открытый документ.")
    doc = matches[0]
    if (int(doc.DocumentType) != number_type or not sdk_flag(doc.Visible) or sdk_flag(doc.ReadOnly)):
        raise CadError("ui_target_unavailable", "Проверьте тип, видимость и доступ на запись текущего документа.")
    ref = reference(doc)
    if sum(int(item.Reference) == int(ref) for item in documents) != 1:
        raise CadError("stale_document", "Документ имеет неоднозначную ссылку API7.")
    main = int(port.app.MainWindowHandle)
    focus = session.focus()
    active, view, frame, foreground = focus
    if (active != doc or foreground != main or not main or not frame or
            (number_type in (1, 2) and view is None) or
            port.desktop.process.GetWindowThreadProcessId(frame)[1] != port.pid or
            not port.gui.IsWindowVisible(frame) or port.gui.GetAncestor(frame, 2) != main):
        raise CadError("ui_target_inactive", "Выведите КОМПАС на передний план и выберите указанную вкладку.")
    # COM wrappers may compare equal while their underlying Number or Reference
    # changes. Compare the scalar identities on both sides of the observation.
    view_number, view_ref = _view_identity(view)
    session.require_idle(doc)
    stamp = native_change_stamp(port, doc)
    changed = sdk_flag(doc.Changed)
    disk = file_state(path)
    if not hasattr(session, "ui_command_bindings"):
        session.ui_command_bindings = {}
    prior = session.ui_command_bindings.get(path)
    identity = (doc, ref, document_uid, main, frame)
    if binding is not None and (prior is None or prior[0] != binding or prior[1] != identity):
        raise CadError("stale_document", "Изменился COM-объект документа, открытая вкладка или главное окно.")
    current = prior[0] if prior and prior[1] == identity else uuid.uuid4().hex
    again = session.focus()
    if (again != focus or reference(doc) != ref or _view_identity(again[1]) != (view_number, view_ref)
            or (sdk_flag(doc.Changed), native_change_stamp(port, doc)) != (changed, stamp)
            or file_state(path) != disk or document_path(doc) != path
            or int(doc.DocumentType) != number_type or not sdk_flag(doc.Visible) or sdk_flag(doc.ReadOnly)):
        raise CadError("stale_revision", "Вкладка, состояние документа или файл изменились во время чтения.")
    session.require_idle(doc)
    session.ui_command_bindings[path] = (current, identity)
    return {"path": str(path), "instance": session.instance, "pid": port.pid, "hwnd": main,
            "frame_hwnd": frame, "document_ref": identity[1], "document_uid": document_uid,
            "binding": current, "document_type": kind, "view": view_number, "view_ref": view_ref,
            "modified": changed, "change_stamp": stamp, "disk": list(disk)}
