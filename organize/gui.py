from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import yaml

from organize import fileintel, ledger, settings as app_settings


APP_TITLE = "Organize Desktop"
DEFAULT_PREVIEW_LIMIT = 5000
SCAN_LIMIT = 200_000

# Built-in bundles of extensions so you can tick "Excel" instead of typing
# xlsx, xls, csv... every time. Custom extensions can be added on top.
EXTENSION_GROUPS: Dict[str, List[str]] = {
    "Excel": ["xlsx", "xls", "xlsm", "xlsb", "csv"],
    "Word": ["doc", "docx", "rtf", "odt"],
    "PowerPoint": ["ppt", "pptx"],
    "PDF": ["pdf"],
    "Pictures": ["jpg", "jpeg", "png", "gif", "bmp", "tiff", "webp", "heic", "svg"],
    "Videos": ["mp4", "mov", "avi", "mkv", "wmv", "flv", "webm", "m4v"],
    "Audio": ["mp3", "wav", "flac", "aac", "ogg", "m4a", "wma"],
    "Archives": ["zip", "rar", "7z", "tar", "gz", "bz2"],
    "Code": ["py", "js", "ts", "java", "c", "cpp", "cs", "go", "rs", "rb", "php", "html", "css", "json"],
}

NO_EXTENSION_LABEL = "(no extension)"


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
@dataclass
class RuleRow:
    field: str
    operator: str
    value: str
    destination: str


def normalize_extensions(value: str) -> List[str]:
    parts = []
    for raw in value.replace(";", ",").split(","):
        part = raw.strip().lstrip(".").lower()
        if part:
            parts.append(part)
    return parts


def split_paths(value: str) -> List[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def path_for_yaml(path: str) -> str:
    return str(Path(path).expanduser())


def dump_yaml(config: Dict[str, Any]) -> str:
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=True)


def home_folder(*parts: str) -> str:
    return str(Path.home().joinpath(*parts))


# --------------------------------------------------------------------------- #
# Quick Sort config builder (unchanged behaviour, kept tab-stable)
# --------------------------------------------------------------------------- #
# the organizer must never move/sort the history ledger or FIS sidecars
LEDGER_EXCLUDE_FILES = [f"*{ledger.LEDGER_EXT}", ledger.FIS_META]


def common_location(path: str, recursive: bool) -> Dict[str, Any]:
    data: Dict[str, Any] = {"path": path_for_yaml(path), "exclude_files": list(LEDGER_EXCLUDE_FILES)}
    if recursive:
        data["max_depth"] = None
    return data


def build_rule_config(
    *,
    source_paths: List[str],
    destination: str,
    mode: str,
    recursive: bool,
    apply_rules: bool,
    rule_mode: str,
    custom_rules: List[RuleRow],
    date_basis: str,
    copy_instead: bool = False,
) -> Dict[str, Any]:
    if not source_paths:
        raise ValueError("Add at least one source folder.")
    if not destination:
        raise ValueError("Choose a destination folder.")

    destination = str(Path(destination).expanduser())
    locations = [common_location(path, recursive) for path in source_paths]
    action_name = "copy" if copy_instead else "move"
    rules: List[Dict[str, Any]] = []

    def action(dest: str) -> Dict[str, Any]:
        return {action_name: {"dest": dest, "on_conflict": "rename_new"}}

    if mode == "Extension":
        rules.append(
            {
                "name": "Sort files by extension",
                "locations": locations,
                "subfolders": recursive,
                "filters": ["extension"],
                "actions": [
                    action(
                        os.path.join(
                            destination,
                            "{extension.upper() if extension else 'NO_EXTENSION'}",
                            "",
                        )
                    )
                ],
            }
        )
    elif mode == "Alphabet":
        rules.append(
            {
                "name": "Sort files alphabetically",
                "locations": locations,
                "subfolders": recursive,
                "filters": ["name"],
                "actions": [
                    action(
                        os.path.join(
                            destination,
                            "{path.name[0].upper() if path.name else '_'}",
                            "",
                        )
                    )
                ],
            }
        )
    elif mode == "Date":
        filter_name = "created" if date_basis == "Created" else "lastmodified"
        rules.append(
            {
                "name": f"Sort files by {date_basis.lower()} date",
                "locations": locations,
                "subfolders": recursive,
                "filters": [filter_name],
                "actions": [
                    action(
                        os.path.join(
                            destination,
                            "{" + filter_name + ".strftime('%Y-%m-%d')}",
                            "",
                        )
                    )
                ],
            }
        )
    elif mode == "Size":
        size_rules = [
            ("Tiny files", "<100kb", "Tiny"),
            ("Small files", ">=100kb, <10mb", "Small"),
            ("Medium files", ">=10mb, <1gb", "Medium"),
            ("Huge files", ">=1gb", "Huge"),
        ]
        for name, condition, folder in size_rules:
            rules.append(
                {
                    "name": name,
                    "locations": locations,
                    "subfolders": recursive,
                    "filters": [{"size": condition}],
                    "actions": [action(os.path.join(destination, folder, ""))],
                }
            )
    elif mode == "Type":
        rules.append(
            {
                "name": "Sort files by type",
                "locations": locations,
                "subfolders": recursive,
                "filters": ["extension"],
                "actions": [
                    action(
                        os.path.join(
                            destination,
                            "Files",
                            "{extension.upper() if extension else 'NO_EXTENSION'}",
                            "",
                        )
                    )
                ],
            }
        )
        rules.append(
            {
                "name": "Sort folders",
                "targets": "dirs",
                "locations": locations,
                "subfolders": recursive,
                "filters": ["name"],
                "actions": [action(os.path.join(destination, "Folders", ""))],
            }
        )
    elif mode in {"Custom", "Rules"}:
        if apply_rules and custom_rules:
            rules.append(
                build_custom_rule(
                    locations=locations,
                    destination=destination,
                    recursive=recursive,
                    rule_mode=rule_mode,
                    custom_rules=custom_rules,
                    action=action,
                )
            )
        else:
            rules.append(
                {
                    "name": "Move everything",
                    "locations": locations,
                    "subfolders": recursive,
                    "actions": [action(os.path.join(destination, ""))],
                }
            )
    else:
        raise ValueError(f"Unknown mode: {mode}")

    return {"rules": rules}


def build_custom_rule(
    *,
    locations: List[Dict[str, Any]],
    destination: str,
    recursive: bool,
    rule_mode: str,
    custom_rules: List[RuleRow],
    action,
) -> Dict[str, Any]:
    filters: List[Any] = []
    dest = custom_rules[-1].destination.strip() if custom_rules else ""
    if not dest:
        dest = "Matched"

    for row in custom_rules:
        field_name = row.field
        operator = row.operator
        value = row.value.strip()
        if not value and field_name != "Size":
            continue

        if field_name == "Name":
            filters.append({"name": {operator.lower(): value, "case_sensitive": False}})
        elif field_name == "Extension":
            exts = normalize_extensions(value)
            filters.append({"extension": exts if len(exts) != 1 else exts[0]})
        elif field_name == "Size":
            filters.append({"size": value or ">0"})
        elif field_name == "Created Older Than Days":
            filters.append({"created": {"days": int(value), "mode": "older"}})
        elif field_name == "Modified Older Than Days":
            filters.append({"lastmodified": {"days": int(value), "mode": "older"}})

    if not filters:
        raise ValueError("Add at least one usable custom rule.")

    return {
        "name": "Custom GUI rule",
        "locations": locations,
        "subfolders": recursive,
        "filter_mode": "any" if rule_mode == "OR" else "all",
        "filters": filters,
        "actions": [action(os.path.join(destination, dest, ""))],
    }


def iter_items(paths: Iterable[str], recursive: bool, limit: int = DEFAULT_PREVIEW_LIMIT):
    seen = 0
    for source in paths:
        root = Path(source).expanduser()
        if not root.exists():
            continue
        iterator = root.rglob("*") if recursive else root.iterdir()
        for item in iterator:
            if seen >= limit:
                return
            if item.name.startswith("."):
                continue
            seen += 1
            yield item


def preview_bucket(path: Path, mode: str, date_basis: str) -> str:
    if mode == "Extension":
        return path.suffix.lstrip(".").upper() or "NO_EXTENSION"
    if mode == "Alphabet":
        return path.name[:1].upper() or "_"
    if mode == "Date":
        stamp = path.stat().st_ctime if date_basis == "Created" else path.stat().st_mtime
        import datetime as _dt

        return _dt.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")
    if mode == "Size":
        size = path.stat().st_size if path.is_file() else 0
        if size < 100_000:
            return "Tiny"
        if size < 10_000_000:
            return "Small"
        if size < 1_000_000_000:
            return "Medium"
        return "Huge"
    if mode == "Type":
        if path.is_dir():
            return "Folders"
        return f"Files/{path.suffix.lstrip('.').upper() or 'NO_EXTENSION'}"
    return "Matched"


# --------------------------------------------------------------------------- #
# Workflow model (multi-stage, ignore folders, save/load)
# --------------------------------------------------------------------------- #
@dataclass
class Stage:
    name: str
    extensions: List[str] = field(default_factory=list)
    name_contains: str = ""
    destination: str = ""
    copy_instead: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "extensions": list(self.extensions),
            "name_contains": self.name_contains,
            "destination": self.destination,
            "copy_instead": self.copy_instead,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Stage":
        return cls(
            name=data.get("name", "Stage"),
            extensions=list(data.get("extensions", [])),
            name_contains=data.get("name_contains", ""),
            destination=data.get("destination", ""),
            copy_instead=bool(data.get("copy_instead", False)),
        )

    def label(self) -> str:
        if self.extensions:
            kinds = ", ".join(self.extensions)
        else:
            kinds = "all files"
        extra = f" name~'{self.name_contains}'" if self.name_contains else ""
        verb = "copy" if self.copy_instead else "move"
        return f"{self.name}: {verb} [{kinds}]{extra} -> {self.destination}"


@dataclass
class Workflow:
    name: str
    sources: List[str] = field(default_factory=list)
    ignore_dirs: List[str] = field(default_factory=list)
    recursive: bool = True
    stages: List[Stage] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "sources": list(self.sources),
            "ignore_dirs": list(self.ignore_dirs),
            "recursive": self.recursive,
            "stages": [stage.to_dict() for stage in self.stages],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Workflow":
        return cls(
            name=data.get("name", "Workflow"),
            sources=list(data.get("sources", [])),
            ignore_dirs=list(data.get("ignore_dirs", [])),
            recursive=bool(data.get("recursive", True)),
            stages=[Stage.from_dict(s) for s in data.get("stages", [])],
        )


def workflow_location(path: str, recursive: bool, ignore_dirs: List[str]) -> Dict[str, Any]:
    data: Dict[str, Any] = {"path": path_for_yaml(path), "exclude_files": list(LEDGER_EXCLUDE_FILES)}
    if recursive:
        data["max_depth"] = None
    if ignore_dirs:
        data["exclude_dirs"] = sorted({d.strip() for d in ignore_dirs if d.strip()})
    return data


def build_stage_rule(stage: Stage, locations: List[Dict[str, Any]], recursive: bool) -> Dict[str, Any]:
    filters: List[Any] = []
    exts = [e.strip().lstrip(".").lower() for e in stage.extensions if e.strip()]
    if exts:
        filters.append({"extension": exts})
    if stage.name_contains.strip():
        filters.append(
            {"name": {"contains": stage.name_contains.strip(), "case_sensitive": False}}
        )

    action_name = "copy" if stage.copy_instead else "move"
    dest = str(Path(stage.destination).expanduser())
    rule: Dict[str, Any] = {
        "name": stage.name or "Stage",
        "locations": locations,
        "subfolders": recursive,
    }
    if filters:
        rule["filters"] = filters
        if len(filters) > 1:
            rule["filter_mode"] = "all"
    rule["actions"] = [
        {action_name: {"dest": os.path.join(dest, ""), "on_conflict": "rename_new"}}
    ]
    return rule


def build_workflow_config(workflow: Workflow) -> Dict[str, Any]:
    if not workflow.sources:
        raise ValueError("Add at least one source folder.")
    if not workflow.stages:
        raise ValueError("Add at least one stage (for example: Excel -> Documents/Excel).")

    locations = [
        workflow_location(path, workflow.recursive, workflow.ignore_dirs)
        for path in workflow.sources
    ]
    rules: List[Dict[str, Any]] = []
    for stage in workflow.stages:
        if not stage.destination.strip():
            raise ValueError(f"Stage '{stage.name}' needs a destination folder.")
        rules.append(build_stage_rule(stage, locations, workflow.recursive))
    return {"rules": rules}


def _ignored(path: Path, ignore: set) -> bool:
    return any(part.lower() in ignore for part in path.parts)


def scan_extensions(
    sources: List[str], recursive: bool, ignore_dirs: List[str], limit: int = SCAN_LIMIT
) -> Dict[str, int]:
    ignore = {d.strip().lower() for d in ignore_dirs if d.strip()}
    counts: Dict[str, int] = {}
    seen = 0
    for source in sources:
        root = Path(source).expanduser()
        if not root.exists():
            continue
        iterator = root.rglob("*") if recursive else root.iterdir()
        for item in iterator:
            if seen >= limit:
                return counts
            try:
                if _ignored(item, ignore):
                    continue
                if not item.is_file():
                    continue
            except OSError:
                continue
            ext = item.suffix.lstrip(".").lower() or NO_EXTENSION_LABEL
            counts[ext] = counts.get(ext, 0) + 1
            seen += 1
    return counts


def count_stage_matches(
    stage: Stage, sources: List[str], recursive: bool, ignore_dirs: List[str]
) -> int:
    ignore = {d.strip().lower() for d in ignore_dirs if d.strip()}
    wanted = {e.strip().lstrip(".").lower() for e in stage.extensions if e.strip()}
    sub = stage.name_contains.strip().lower()
    total = 0
    seen = 0
    for source in sources:
        root = Path(source).expanduser()
        if not root.exists():
            continue
        iterator = root.rglob("*") if recursive else root.iterdir()
        for item in iterator:
            if seen >= SCAN_LIMIT:
                return total
            try:
                if _ignored(item, ignore):
                    continue
                if not item.is_file():
                    continue
            except OSError:
                continue
            seen += 1
            ext = item.suffix.lstrip(".").lower()
            if wanted and ext not in wanted:
                continue
            if sub and sub not in item.name.lower():
                continue
            total += 1
    return total


# --------------------------------------------------------------------------- #
# Workflow persistence (starters shipped in code, user copies on disk)
# --------------------------------------------------------------------------- #
def workflows_dir() -> Path:
    return Path.home() / ".organize_gui" / "workflows"


def list_saved_workflows() -> List[str]:
    directory = workflows_dir()
    if not directory.exists():
        return []
    return sorted(p.stem for p in directory.glob("*.json"))


def load_saved_workflow(name: str) -> Workflow:
    path = workflows_dir() / f"{name}.json"
    return Workflow.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save_workflow(workflow: Workflow) -> Path:
    directory = workflows_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{workflow.name}.json"
    path.write_text(json.dumps(workflow.to_dict(), indent=2), encoding="utf-8")
    return path


def delete_saved_workflow(name: str) -> None:
    path = workflows_dir() / f"{name}.json"
    if path.exists():
        path.unlink()


def starter_workflows() -> Dict[str, Workflow]:
    """A couple of ready-to-run examples so the first launch is useful."""
    return {
        "Excel: Desktop -> Documents": Workflow(
            name="Excel: Desktop -> Documents",
            sources=[home_folder("Desktop"), home_folder("Documents")],
            ignore_dirs=[],
            recursive=False,
            stages=[
                Stage(
                    name="Gather Excel files",
                    extensions=list(EXTENSION_GROUPS["Excel"]),
                    destination=home_folder("Documents", "Excel"),
                )
            ],
        ),
        "Pictures: Desktop -> Pictures": Workflow(
            name="Pictures: Desktop -> Pictures",
            sources=[home_folder("Desktop")],
            ignore_dirs=[],
            recursive=False,
            stages=[
                Stage(
                    name="Gather pictures",
                    extensions=list(EXTENSION_GROUPS["Pictures"]),
                    destination=home_folder("Pictures", "From Desktop"),
                )
            ],
        ),
        "Downloads cleanup": Workflow(
            name="Downloads cleanup",
            sources=[home_folder("Downloads")],
            ignore_dirs=[],
            recursive=False,
            stages=[
                Stage("Excel", list(EXTENSION_GROUPS["Excel"]), "", home_folder("Documents", "Excel")),
                Stage("PDFs", list(EXTENSION_GROUPS["PDF"]), "", home_folder("Documents", "PDF")),
                Stage("Pictures", list(EXTENSION_GROUPS["Pictures"]), "", home_folder("Pictures", "From Downloads")),
                Stage("Archives", list(EXTENSION_GROUPS["Archives"]), "", home_folder("Downloads", "Archives")),
            ],
        ),
    }


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
class OrganizeGui(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1280x820")
        self.minsize(1040, 680)

        # Quick Sort state
        self.source_var = tk.StringVar()
        self.destination_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="Extension")
        self.recursive_var = tk.BooleanVar(value=True)
        self.copy_var = tk.BooleanVar(value=False)
        self.apply_rules_var = tk.BooleanVar(value=True)
        self.rule_mode_var = tk.StringVar(value="AND")
        self.date_basis_var = tk.StringVar(value="Modified")
        self.status_var = tk.StringVar(value="Ready.")
        self.rules: List[RuleRow] = []

        # Workflow state
        self.workflow_stages: List[Stage] = []
        self.scanned_exts: List[Tuple[str, int]] = []
        self.wf_status_var = tk.StringVar(value="Build a workflow, scan, then add stages.")

        # persistent settings (NLP threshold, default process)
        self.settings = app_settings.load_settings()

        # File Intelligence state
        self.fi_url_var = tk.StringVar(value=fileintel.FIS_DEFAULT_URL)
        self.fi_folder_var = tk.StringVar()
        self.fi_status_var = tk.StringVar(value="Pick a folder + a renaming process, then Scan.")
        self.fi_process_var = tk.StringVar(value=self.settings["renaming_process"])
        self.fi_threshold_var = tk.StringVar(value=str(self.settings["nlp_threshold"]))
        self.fi_rows: List[Dict[str, Any]] = []
        self.fi_checked: set = set()
        self.fi_connected = False
        self.fi_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()

        # History ledger state
        self.hist_interval_var = tk.StringVar(value=str(int(ledger.DEFAULT_INTERVAL)))
        self.hist_status_var = tk.StringVar(value="History watcher is stopped.")
        self.hist_watcher_thread: Optional[threading.Thread] = None
        self.hist_stop_event: Optional[threading.Event] = None

        # output is routed per-tab via (target, text) tuples
        self.output_queue: "queue.Queue[Tuple[str, str]]" = queue.Queue()
        self.yaml_widgets: Dict[str, tk.Text] = {}
        self.output_widgets: Dict[str, tk.Text] = {}

        self._build_ui()
        self._apply_dark_theme()
        self.after(150, self._drain_output_queue)
        self.after(150, self._fi_drain)
        self._refresh_yaml_and_preview()
        self._wf_populate_workflow_list()
        self._wf_refresh_yaml_and_preview()

    # ----- dark ("blacked out") theme -----
    def _apply_dark_theme(self) -> None:
        bg = "#121212"      # window
        panel = "#1e1e1e"   # frames / panels
        field = "#2a2a2a"   # entries, lists, tables
        fg = "#e6e6e6"      # main text
        sub = "#b8b8b8"     # secondary text
        sel = "#0a4d8c"     # selection / accent
        border = "#3c3c3c"
        disabled = "#6b6b6b"

        self.configure(bg=bg)
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=panel, foreground=fg, fieldbackground=field,
                        bordercolor=border, lightcolor=panel, darkcolor=panel,
                        troughcolor=field, insertcolor=fg, arrowcolor=fg)
        style.configure("TFrame", background=panel)
        style.configure("TLabel", background=panel, foreground=fg)
        style.configure("TLabelframe", background=panel, foreground=fg, bordercolor=border)
        style.configure("TLabelframe.Label", background=panel, foreground=sub)
        style.configure("TButton", background=field, foreground=fg, bordercolor=border, focuscolor=sel)
        style.map("TButton",
                  background=[("pressed", sel), ("active", "#37373d"), ("disabled", panel)],
                  foreground=[("disabled", disabled)])
        style.configure("TCheckbutton", background=panel, foreground=fg)
        style.map("TCheckbutton", background=[("active", panel)], foreground=[("disabled", disabled)])
        style.configure("TRadiobutton", background=panel, foreground=fg)
        style.map("TRadiobutton", background=[("active", panel)])
        style.configure("TEntry", fieldbackground=field, foreground=fg, insertcolor=fg, bordercolor=border)
        style.map("TEntry", fieldbackground=[("disabled", panel)], foreground=[("disabled", disabled)])
        style.configure("TSpinbox", fieldbackground=field, foreground=fg, insertcolor=fg,
                        arrowcolor=fg, bordercolor=border)
        style.configure("TCombobox", fieldbackground=field, foreground=fg, background=field,
                        arrowcolor=fg, bordercolor=border)
        style.map("TCombobox",
                  fieldbackground=[("readonly", field), ("disabled", panel)],
                  foreground=[("readonly", fg), ("disabled", disabled)])
        style.configure("TNotebook", background=bg, bordercolor=border)
        style.configure("TNotebook.Tab", background=panel, foreground=sub, padding=(12, 6))
        style.map("TNotebook.Tab", background=[("selected", field)], foreground=[("selected", fg)])
        style.configure("Treeview", background=field, fieldbackground=field, foreground=fg,
                        bordercolor=border, rowheight=22)
        style.configure("Treeview.Heading", background=panel, foreground=sub, bordercolor=border)
        style.map("Treeview.Heading", background=[("active", "#37373d")])
        style.map("Treeview", background=[("selected", sel)], foreground=[("selected", "#ffffff")])
        style.configure("Vertical.TScrollbar", background=panel, troughcolor=bg,
                        bordercolor=border, arrowcolor=fg)
        style.configure("Horizontal.TScrollbar", background=panel, troughcolor=bg,
                        bordercolor=border, arrowcolor=fg)

        # combobox drop-down list (a tk Listbox under the hood)
        self.option_add("*TCombobox*Listbox.background", field)
        self.option_add("*TCombobox*Listbox.foreground", fg)
        self.option_add("*TCombobox*Listbox.selectBackground", sel)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

        # restyle plain tk widgets (Text, Listbox) that ttk styles don't reach
        self._restyle_tk_widgets(self, field, fg, sel, border)

        # blacken the native Windows title bar too
        self._dark_title_bar()
        self.after(40, self._dark_title_bar)

    def _dark_title_bar(self) -> None:
        if not sys.platform.startswith("win"):
            return
        try:
            import ctypes

            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            value = ctypes.c_int(1)
            for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE: 20 (Win10 1903+), 19 older
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
                )
        except Exception:
            pass  # cosmetic only; never fail launch over the title bar

    def _restyle_tk_widgets(self, widget, field, fg, sel, border) -> None:
        for child in widget.winfo_children():
            cls = child.winfo_class()
            if cls in ("Text", "Listbox"):
                opts = dict(
                    background=field, foreground=fg,
                    selectbackground=sel, selectforeground="#ffffff",
                    highlightbackground=border, highlightcolor=sel,
                    relief="flat", borderwidth=1,
                )
                if cls == "Text":
                    opts["insertbackground"] = fg  # Listbox has no insert cursor
                try:
                    child.configure(**opts)
                except tk.TclError:
                    pass
            self._restyle_tk_widgets(child, field, fg, sel, border)

    # ----- top-level layout: notebook with two tabs -----
    def _build_ui(self) -> None:
        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True)

        quick_tab = ttk.Frame(notebook)
        workflow_tab = ttk.Frame(notebook)
        fileintel_tab = ttk.Frame(notebook)
        history_tab = ttk.Frame(notebook)
        settings_tab = ttk.Frame(notebook)
        notebook.add(quick_tab, text="Quick Sort")
        notebook.add(workflow_tab, text="Workflow Builder")
        notebook.add(fileintel_tab, text="File Intelligence")
        notebook.add(history_tab, text="History")
        notebook.add(settings_tab, text="Settings")

        self._build_quick_tab(quick_tab)
        self._build_workflow_tab(workflow_tab)
        self._build_fileintel_tab(fileintel_tab)
        self._build_history_tab(history_tab)
        self._build_settings_tab(settings_tab)

        bottom = ttk.Frame(self, padding=(12, 0, 12, 8))
        bottom.pack(fill="x", side="bottom")
        ttk.Label(bottom, textvariable=self.status_var).pack(side="left")

    # ----------------------------------------------------------------- #
    # Quick Sort tab (preserved behaviour)
    # ----------------------------------------------------------------- #
    def _build_quick_tab(self, root: ttk.Frame) -> None:
        root.columnconfigure(0, weight=0)
        root.columnconfigure(1, weight=1)
        root.columnconfigure(2, weight=1)
        root.rowconfigure(1, weight=1)

        top = ttk.Frame(root, padding=(12, 10))
        top.grid(row=0, column=0, columnspan=3, sticky="ew")
        top.columnconfigure(1, weight=1)
        top.columnconfigure(4, weight=1)

        ttk.Label(top, text="Source").grid(row=0, column=0, sticky="w")
        ttk.Entry(top, textvariable=self.source_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(top, text="Add Folder", command=self._choose_source).grid(row=0, column=2, padx=3)

        ttk.Label(top, text="Destination").grid(row=0, column=3, sticky="e", padx=(16, 0))
        ttk.Entry(top, textvariable=self.destination_var).grid(row=0, column=4, sticky="ew", padx=6)
        ttk.Button(top, text="Choose", command=self._choose_destination).grid(row=0, column=5, padx=3)

        left = ttk.Frame(root, padding=12)
        left.grid(row=1, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)

        ttk.Label(left, text="Organizer").grid(row=0, column=0, sticky="w")
        mode = ttk.Combobox(
            left,
            textvariable=self.mode_var,
            values=["Type", "Extension", "Date", "Alphabet", "Size", "Custom", "Rules"],
            state="readonly",
        )
        mode.grid(row=1, column=0, sticky="ew", pady=(3, 12))
        mode.bind("<<ComboboxSelected>>", lambda _e: self._refresh_yaml_and_preview())

        ttk.Checkbutton(
            left,
            text="Include subfolders",
            variable=self.recursive_var,
            command=self._refresh_yaml_and_preview,
        ).grid(row=2, column=0, sticky="w")
        ttk.Checkbutton(
            left,
            text="Copy instead of move",
            variable=self.copy_var,
            command=self._refresh_yaml_and_preview,
        ).grid(row=3, column=0, sticky="w")

        date_frame = ttk.LabelFrame(left, text="Date mode", padding=8)
        date_frame.grid(row=4, column=0, sticky="ew", pady=10)
        ttk.Radiobutton(
            date_frame,
            text="Modified",
            variable=self.date_basis_var,
            value="Modified",
            command=self._refresh_yaml_and_preview,
        ).pack(anchor="w")
        ttk.Radiobutton(
            date_frame,
            text="Created",
            variable=self.date_basis_var,
            value="Created",
            command=self._refresh_yaml_and_preview,
        ).pack(anchor="w")

        rules_frame = ttk.LabelFrame(left, text="Rules", padding=8)
        rules_frame.grid(row=5, column=0, sticky="ew", pady=10)
        rules_frame.columnconfigure(1, weight=1)
        ttk.Checkbutton(
            rules_frame,
            text="Apply custom rules",
            variable=self.apply_rules_var,
            command=self._refresh_yaml_and_preview,
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(rules_frame, text="Process as").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Combobox(
            rules_frame,
            textvariable=self.rule_mode_var,
            values=["AND", "OR"],
            state="readonly",
            width=8,
        ).grid(row=1, column=1, sticky="w", pady=(6, 0))

        self.rule_field = tk.StringVar(value="Name")
        self.rule_operator = tk.StringVar(value="contains")
        self.rule_value = tk.StringVar()
        self.rule_dest = tk.StringVar(value="Matched")

        ttk.Combobox(
            rules_frame,
            textvariable=self.rule_field,
            values=[
                "Name",
                "Extension",
                "Size",
                "Created Older Than Days",
                "Modified Older Than Days",
            ],
            state="readonly",
        ).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 2))
        ttk.Combobox(
            rules_frame,
            textvariable=self.rule_operator,
            values=["contains", "startswith", "endswith"],
            state="readonly",
        ).grid(row=3, column=0, columnspan=2, sticky="ew", pady=2)
        ttk.Entry(rules_frame, textvariable=self.rule_value).grid(row=4, column=0, columnspan=2, sticky="ew", pady=2)
        ttk.Entry(rules_frame, textvariable=self.rule_dest).grid(row=5, column=0, columnspan=2, sticky="ew", pady=2)
        ttk.Button(rules_frame, text="Add Rule", command=self._add_rule).grid(row=6, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(rules_frame, text="Clear", command=self._clear_rules).grid(row=6, column=1, sticky="ew", pady=(8, 0), padx=(4, 0))

        self.rules_list = tk.Listbox(left, height=7)
        self.rules_list.grid(row=6, column=0, sticky="ew", pady=(2, 10))

        ttk.Button(left, text="Simulate", command=lambda: self._run_quick(simulate=True)).grid(row=7, column=0, sticky="ew", pady=(10, 4))
        ttk.Button(left, text="Organize for real", command=lambda: self._run_quick(simulate=False)).grid(row=8, column=0, sticky="ew")

        center = ttk.Frame(root, padding=12)
        center.grid(row=1, column=1, sticky="nsew")
        center.rowconfigure(1, weight=1)
        center.columnconfigure(0, weight=1)

        ttk.Label(center, text="Preview").grid(row=0, column=0, sticky="w")
        self.preview = ttk.Treeview(center, columns=("count",), show="tree headings")
        self.preview.heading("#0", text="Folder")
        self.preview.heading("count", text="Items")
        self.preview.column("count", width=80, anchor="e")
        self.preview.grid(row=1, column=0, sticky="nsew", pady=(6, 10))

        buttons = ttk.Frame(center)
        buttons.grid(row=2, column=0, sticky="ew")
        buttons.columnconfigure(0, weight=1)
        buttons.columnconfigure(1, weight=1)
        ttk.Button(buttons, text="Refresh Preview", command=self._refresh_yaml_and_preview).grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(buttons, text="Save YAML", command=self._save_yaml).grid(row=0, column=1, sticky="ew", padx=(4, 0))

        right = ttk.Frame(root, padding=12)
        right.grid(row=1, column=2, sticky="nsew")
        right.rowconfigure(1, weight=1)
        right.rowconfigure(3, weight=1)
        right.columnconfigure(0, weight=1)

        ttk.Label(right, text="Generated config").grid(row=0, column=0, sticky="w")
        quick_yaml = tk.Text(right, height=16, wrap="none")
        quick_yaml.grid(row=1, column=0, sticky="nsew", pady=(6, 12))
        self.yaml_widgets["quick"] = quick_yaml

        ttk.Label(right, text="Run output").grid(row=2, column=0, sticky="w")
        quick_output = tk.Text(right, height=14, wrap="word")
        quick_output.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        self.output_widgets["quick"] = quick_output

    # ----------------------------------------------------------------- #
    # Workflow Builder tab
    # ----------------------------------------------------------------- #
    def _build_workflow_tab(self, root: ttk.Frame) -> None:
        root.columnconfigure(0, weight=1)
        root.columnconfigure(1, weight=1)
        root.rowconfigure(1, weight=1)

        # --- saved workflows bar ---
        bar = ttk.Frame(root, padding=(12, 10))
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")
        bar.columnconfigure(1, weight=1)
        ttk.Label(bar, text="Workflow").grid(row=0, column=0, sticky="w")
        self.wf_name_var = tk.StringVar(value="My workflow")
        ttk.Entry(bar, textvariable=self.wf_name_var).grid(row=0, column=1, sticky="ew", padx=6)
        self.wf_saved_var = tk.StringVar()
        self.wf_saved_combo = ttk.Combobox(bar, textvariable=self.wf_saved_var, state="readonly", width=34)
        self.wf_saved_combo.grid(row=0, column=2, padx=6)
        ttk.Button(bar, text="Load", command=self._wf_load_selected).grid(row=0, column=3, padx=2)
        ttk.Button(bar, text="Save", command=self._wf_save).grid(row=0, column=4, padx=2)
        ttk.Button(bar, text="Delete", command=self._wf_delete).grid(row=0, column=5, padx=2)

        # --- left column: sources, ignore, scan, stage builder ---
        left = ttk.Frame(root, padding=12)
        left.grid(row=1, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(7, weight=1)

        # sources
        src = ttk.LabelFrame(left, text="Source folders (clean these out)", padding=8)
        src.grid(row=0, column=0, sticky="ew")
        src.columnconfigure(0, weight=1)
        self.wf_source_list = tk.Listbox(src, height=3)
        self.wf_source_list.grid(row=0, column=0, sticky="ew")
        src_btns = ttk.Frame(src)
        src_btns.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        ttk.Button(src_btns, text="Add", width=8, command=self._wf_add_source).pack(fill="x")
        ttk.Button(src_btns, text="Remove", width=8, command=self._wf_remove_source).pack(fill="x", pady=(4, 0))

        # ignore
        ign = ttk.LabelFrame(left, text="Ignore folders (skip these)", padding=8)
        ign.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        ign.columnconfigure(0, weight=1)
        self.wf_ignore_list = tk.Listbox(ign, height=3)
        self.wf_ignore_list.grid(row=0, column=0, sticky="ew")
        ign_btns = ttk.Frame(ign)
        ign_btns.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        ttk.Button(ign_btns, text="Add folder", width=10, command=self._wf_add_ignore_folder).pack(fill="x")
        ttk.Button(ign_btns, text="Add name", width=10, command=self._wf_add_ignore_pattern).pack(fill="x", pady=(4, 0))
        ttk.Button(ign_btns, text="Remove", width=10, command=self._wf_remove_ignore).pack(fill="x", pady=(4, 0))

        ttk.Checkbutton(
            left,
            text="Include subfolders",
            variable=self.recursive_var,
            command=self._wf_refresh_yaml_and_preview,
        ).grid(row=2, column=0, sticky="w", pady=(8, 0))

        # scan + extension picker
        scan = ttk.LabelFrame(left, text="Pre-scan: pick the file types to move", padding=8)
        scan.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        scan.columnconfigure(0, weight=1)
        ttk.Button(scan, text="Scan source folders", command=self._wf_scan).grid(row=0, column=0, sticky="ew")

        groups = ttk.Frame(scan)
        groups.grid(row=1, column=0, sticky="ew", pady=(8, 4))
        ttk.Label(groups, text="Quick pick:").pack(side="left")
        for name in EXTENSION_GROUPS:
            ttk.Button(groups, text=name, width=9, command=lambda n=name: self._wf_select_group(n)).pack(side="left", padx=2)

        self.wf_ext_list = tk.Listbox(scan, height=8, selectmode="extended", exportselection=False)
        self.wf_ext_list.grid(row=2, column=0, sticky="ew", pady=(4, 0))

        custom = ttk.Frame(scan)
        custom.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        custom.columnconfigure(0, weight=1)
        self.wf_custom_ext_var = tk.StringVar()
        ttk.Entry(custom, textvariable=self.wf_custom_ext_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(custom, text="Add custom extension", command=self._wf_add_custom_ext).grid(row=0, column=1, padx=(6, 0))

        # stage builder
        stage = ttk.LabelFrame(left, text="Turn the selection into a stage", padding=8)
        stage.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        stage.columnconfigure(1, weight=1)
        ttk.Label(stage, text="Stage name").grid(row=0, column=0, sticky="w")
        self.wf_stage_name_var = tk.StringVar(value="Move Excel")
        ttk.Entry(stage, textvariable=self.wf_stage_name_var).grid(row=0, column=1, sticky="ew", padx=6, pady=2)
        ttk.Label(stage, text="Name contains").grid(row=1, column=0, sticky="w")
        self.wf_stage_contains_var = tk.StringVar()
        ttk.Entry(stage, textvariable=self.wf_stage_contains_var).grid(row=1, column=1, sticky="ew", padx=6, pady=2)
        ttk.Label(stage, text="Send to").grid(row=2, column=0, sticky="w")
        self.wf_stage_dest_var = tk.StringVar(value=home_folder("Documents", "Excel"))
        ttk.Entry(stage, textvariable=self.wf_stage_dest_var).grid(row=2, column=1, sticky="ew", padx=6, pady=2)
        ttk.Button(stage, text="...", width=3, command=self._wf_choose_stage_dest).grid(row=2, column=2, pady=2)
        self.wf_stage_copy_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(stage, text="Copy instead of move", variable=self.wf_stage_copy_var).grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Button(stage, text="Add stage from selection", command=self._wf_add_stage).grid(row=4, column=0, columnspan=3, sticky="ew", pady=(6, 0))

        # --- right column: stages, preview, yaml, output, run ---
        right = ttk.Frame(root, padding=12)
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        right.rowconfigure(4, weight=1)
        right.rowconfigure(6, weight=1)

        ttk.Label(right, text="Stages (run top to bottom)").grid(row=0, column=0, sticky="w")
        self.wf_stages_list = tk.Listbox(right, height=6)
        self.wf_stages_list.grid(row=1, column=0, sticky="nsew", pady=(4, 4))
        stage_btns = ttk.Frame(right)
        stage_btns.grid(row=2, column=0, sticky="ew")
        ttk.Button(stage_btns, text="Up", width=6, command=lambda: self._wf_move_stage(-1)).pack(side="left")
        ttk.Button(stage_btns, text="Down", width=6, command=lambda: self._wf_move_stage(1)).pack(side="left", padx=(4, 0))
        ttk.Button(stage_btns, text="Remove stage", command=self._wf_remove_stage).pack(side="left", padx=(4, 0))
        ttk.Button(stage_btns, text="Clear all", command=self._wf_clear_stages).pack(side="left", padx=(4, 0))

        ttk.Label(right, text="What each stage will move (preview)").grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.wf_preview = ttk.Treeview(right, columns=("count",), show="tree headings", height=5)
        self.wf_preview.heading("#0", text="Stage -> destination")
        self.wf_preview.heading("count", text="Files")
        self.wf_preview.column("count", width=70, anchor="e")
        self.wf_preview.grid(row=4, column=0, sticky="nsew", pady=(4, 4))

        run_btns = ttk.Frame(right)
        run_btns.grid(row=5, column=0, sticky="ew", pady=(4, 4))
        run_btns.columnconfigure(0, weight=1)
        run_btns.columnconfigure(1, weight=1)
        run_btns.columnconfigure(2, weight=1)
        ttk.Button(run_btns, text="Refresh preview", command=self._wf_refresh_yaml_and_preview).grid(row=0, column=0, sticky="ew", padx=(0, 3))
        ttk.Button(run_btns, text="Simulate", command=lambda: self._wf_run(simulate=True)).grid(row=0, column=1, sticky="ew", padx=3)
        ttk.Button(run_btns, text="Organize for real", command=lambda: self._wf_run(simulate=False)).grid(row=0, column=2, sticky="ew", padx=(3, 0))

        ttk.Label(right, text="Generated config / run output").grid(row=6, column=0, sticky="w", pady=(6, 0))
        wf_yaml = tk.Text(right, height=8, wrap="none")
        wf_yaml.grid(row=7, column=0, sticky="nsew", pady=(4, 4))
        self.yaml_widgets["workflow"] = wf_yaml
        wf_output = tk.Text(right, height=8, wrap="word")
        wf_output.grid(row=8, column=0, sticky="nsew")
        self.output_widgets["workflow"] = wf_output

        ttk.Label(right, textvariable=self.wf_status_var).grid(row=9, column=0, sticky="w", pady=(4, 0))

    # ----------------------------------------------------------------- #
    # Quick Sort callbacks
    # ----------------------------------------------------------------- #
    def _choose_source(self) -> None:
        selected = filedialog.askdirectory(title="Choose source folder")
        if not selected:
            return
        current = split_paths(self.source_var.get())
        if selected not in current:
            current.append(selected)
        self.source_var.set("\n".join(current))
        if not self.destination_var.get().strip():
            self.destination_var.set(str(Path(selected) / "_organized"))
        self._refresh_yaml_and_preview()

    def _choose_destination(self) -> None:
        selected = filedialog.askdirectory(title="Choose destination folder")
        if selected:
            self.destination_var.set(selected)
            self._refresh_yaml_and_preview()

    def _add_rule(self) -> None:
        row = RuleRow(
            field=self.rule_field.get(),
            operator=self.rule_operator.get(),
            value=self.rule_value.get(),
            destination=self.rule_dest.get() or "Matched",
        )
        self.rules.append(row)
        self.rules_list.insert("end", f"{row.field} {row.operator} {row.value} -> {row.destination}")
        self._refresh_yaml_and_preview()

    def _clear_rules(self) -> None:
        self.rules.clear()
        self.rules_list.delete(0, "end")
        self._refresh_yaml_and_preview()

    def _current_config(self) -> Dict[str, Any]:
        return build_rule_config(
            source_paths=split_paths(self.source_var.get()),
            destination=self.destination_var.get().strip(),
            mode=self.mode_var.get(),
            recursive=self.recursive_var.get(),
            apply_rules=self.apply_rules_var.get(),
            rule_mode=self.rule_mode_var.get(),
            custom_rules=self.rules,
            date_basis=self.date_basis_var.get(),
            copy_instead=self.copy_var.get(),
        )

    def _refresh_yaml_and_preview(self) -> None:
        try:
            config = self._current_config()
            self._set_text(self.yaml_widgets["quick"], dump_yaml(config))
            self._build_preview()
            self.status_var.set("Ready.")
        except Exception as exc:
            self._set_text(self.yaml_widgets["quick"], f"# {exc}\n")
            self.status_var.set(str(exc))

    def _build_preview(self) -> None:
        self.preview.delete(*self.preview.get_children())
        sources = split_paths(self.source_var.get())
        if not sources or not self.destination_var.get().strip():
            return
        counts: Dict[str, int] = {}
        mode = self.mode_var.get()
        for item in iter_items(sources, self.recursive_var.get()):
            try:
                bucket = preview_bucket(item, mode, self.date_basis_var.get())
            except OSError:
                continue
            counts[bucket] = counts.get(bucket, 0) + 1
        for bucket, count in sorted(counts.items()):
            self.preview.insert("", "end", text=bucket, values=(count,))

    def _save_yaml(self) -> None:
        try:
            config = self._current_config()
        except Exception as exc:
            messagebox.showerror(APP_TITLE, str(exc))
            return
        path = filedialog.asksaveasfilename(
            title="Save organize config",
            defaultextension=".yaml",
            filetypes=[("YAML", "*.yaml"), ("YAML", "*.yml"), ("All files", "*.*")],
        )
        if not path:
            return
        Path(path).write_text(dump_yaml(config), encoding="utf-8")
        self.status_var.set(f"Saved {path}")

    def _run_quick(self, simulate: bool) -> None:
        try:
            config = self._current_config()
        except Exception as exc:
            messagebox.showerror(APP_TITLE, str(exc))
            return
        self._start_run(config, simulate, target="quick", status=self.status_var)

    # ----------------------------------------------------------------- #
    # Workflow callbacks
    # ----------------------------------------------------------------- #
    def _wf_add_source(self) -> None:
        selected = filedialog.askdirectory(title="Choose a source folder to clean")
        if selected and selected not in self.wf_source_list.get(0, "end"):
            self.wf_source_list.insert("end", selected)
            self._wf_refresh_yaml_and_preview()

    def _wf_remove_source(self) -> None:
        for index in reversed(self.wf_source_list.curselection()):
            self.wf_source_list.delete(index)
        self._wf_refresh_yaml_and_preview()

    def _wf_add_ignore_folder(self) -> None:
        selected = filedialog.askdirectory(title="Choose a folder to ignore")
        if not selected:
            return
        name = Path(selected).name
        if name and name not in self.wf_ignore_list.get(0, "end"):
            self.wf_ignore_list.insert("end", name)
            self._wf_refresh_yaml_and_preview()

    def _wf_add_ignore_pattern(self) -> None:
        value = self.wf_custom_ext_var.get().strip()
        # reuse the small entry for a quick typed name if it holds text,
        # otherwise prompt via a tiny dialog
        if not value:
            value = _ask_string(self, "Ignore folder name", "Folder name to ignore (e.g. _archive or *backup*):")
        if value and value not in self.wf_ignore_list.get(0, "end"):
            self.wf_ignore_list.insert("end", value)
            self.wf_custom_ext_var.set("")
            self._wf_refresh_yaml_and_preview()

    def _wf_remove_ignore(self) -> None:
        for index in reversed(self.wf_ignore_list.curselection()):
            self.wf_ignore_list.delete(index)
        self._wf_refresh_yaml_and_preview()

    def _wf_scan(self) -> None:
        sources = list(self.wf_source_list.get(0, "end"))
        if not sources:
            messagebox.showinfo(APP_TITLE, "Add at least one source folder first.")
            return
        self.wf_status_var.set("Scanning...")
        self.update_idletasks()
        counts = scan_extensions(sources, self.recursive_var.get(), list(self.wf_ignore_list.get(0, "end")))
        self.scanned_exts = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        self.wf_ext_list.delete(0, "end")
        for ext, count in self.scanned_exts:
            self.wf_ext_list.insert("end", f"{ext}  —  {count} files")
        total = sum(counts.values())
        self.wf_status_var.set(f"Found {len(counts)} file types, {total} files. Tick the ones to move.")

    def _ext_at(self, index: int) -> str:
        return self.scanned_exts[index][0]

    def _wf_select_group(self, group: str) -> None:
        wanted = {e.lower() for e in EXTENSION_GROUPS.get(group, [])}
        if not self.scanned_exts:
            # no scan yet: drop the group straight into a stage selection by
            # showing them in the list so the user can add a stage
            self.scanned_exts = [(e, 0) for e in EXTENSION_GROUPS.get(group, [])]
            self.wf_ext_list.delete(0, "end")
            for ext, _ in self.scanned_exts:
                self.wf_ext_list.insert("end", f"{ext}  —  (not scanned)")
        for index in range(self.wf_ext_list.size()):
            if self._ext_at(index) in wanted:
                self.wf_ext_list.selection_set(index)
        self.wf_stage_name_var.set(f"Move {group}")
        self.wf_status_var.set(f"Selected {group} types. Set a destination and add the stage.")

    def _wf_add_custom_ext(self) -> None:
        for ext in normalize_extensions(self.wf_custom_ext_var.get()):
            if ext == NO_EXTENSION_LABEL:
                continue
            if ext not in [e for e, _ in self.scanned_exts]:
                self.scanned_exts.append((ext, 0))
                self.wf_ext_list.insert("end", f"{ext}  —  (custom)")
            # select it
            for index in range(self.wf_ext_list.size()):
                if self._ext_at(index) == ext:
                    self.wf_ext_list.selection_set(index)
        self.wf_custom_ext_var.set("")

    def _wf_selected_extensions(self) -> List[str]:
        exts: List[str] = []
        for index in self.wf_ext_list.curselection():
            ext = self._ext_at(index)
            if ext != NO_EXTENSION_LABEL:
                exts.append(ext)
        return exts

    def _wf_choose_stage_dest(self) -> None:
        selected = filedialog.askdirectory(title="Choose destination for this stage")
        if selected:
            self.wf_stage_dest_var.set(selected)

    def _wf_add_stage(self) -> None:
        dest = self.wf_stage_dest_var.get().strip()
        if not dest:
            messagebox.showinfo(APP_TITLE, "Set a destination folder for this stage.")
            return
        exts = self._wf_selected_extensions()
        contains = self.wf_stage_contains_var.get().strip()
        if not exts and not contains:
            if not messagebox.askyesno(
                APP_TITLE,
                "No file types or name filter selected. This stage will move EVERY file. Continue?",
            ):
                return
        stage = Stage(
            name=self.wf_stage_name_var.get().strip() or f"Stage {len(self.workflow_stages) + 1}",
            extensions=exts,
            name_contains=contains,
            destination=dest,
            copy_instead=self.wf_stage_copy_var.get(),
        )
        self.workflow_stages.append(stage)
        self._wf_redraw_stages()
        self.wf_stage_contains_var.set("")
        self._wf_refresh_yaml_and_preview()

    def _wf_redraw_stages(self) -> None:
        self.wf_stages_list.delete(0, "end")
        for stage in self.workflow_stages:
            self.wf_stages_list.insert("end", stage.label())

    def _wf_remove_stage(self) -> None:
        selection = list(self.wf_stages_list.curselection())
        for index in reversed(selection):
            del self.workflow_stages[index]
        self._wf_redraw_stages()
        self._wf_refresh_yaml_and_preview()

    def _wf_move_stage(self, delta: int) -> None:
        selection = self.wf_stages_list.curselection()
        if not selection:
            return
        index = selection[0]
        new_index = index + delta
        if 0 <= new_index < len(self.workflow_stages):
            self.workflow_stages[index], self.workflow_stages[new_index] = (
                self.workflow_stages[new_index],
                self.workflow_stages[index],
            )
            self._wf_redraw_stages()
            self.wf_stages_list.selection_set(new_index)
            self._wf_refresh_yaml_and_preview()

    def _wf_clear_stages(self) -> None:
        self.workflow_stages.clear()
        self._wf_redraw_stages()
        self._wf_refresh_yaml_and_preview()

    def _wf_current_workflow(self) -> Workflow:
        return Workflow(
            name=self.wf_name_var.get().strip() or "My workflow",
            sources=list(self.wf_source_list.get(0, "end")),
            ignore_dirs=list(self.wf_ignore_list.get(0, "end")),
            recursive=self.recursive_var.get(),
            stages=list(self.workflow_stages),
        )

    def _wf_refresh_yaml_and_preview(self) -> None:
        workflow = self._wf_current_workflow()
        self.wf_preview.delete(*self.wf_preview.get_children())
        try:
            config = build_workflow_config(workflow)
            self._set_text(self.yaml_widgets["workflow"], dump_yaml(config))
        except Exception as exc:
            self._set_text(self.yaml_widgets["workflow"], f"# {exc}\n")
        # per-stage preview counts (best effort)
        if workflow.sources and workflow.stages:
            for stage in workflow.stages:
                try:
                    count = count_stage_matches(stage, workflow.sources, workflow.recursive, workflow.ignore_dirs)
                except OSError:
                    count = 0
                self.wf_preview.insert("", "end", text=f"{stage.name} -> {stage.destination}", values=(count,))

    def _wf_run(self, simulate: bool) -> None:
        workflow = self._wf_current_workflow()
        try:
            config = build_workflow_config(workflow)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, str(exc))
            return
        self._start_run(config, simulate, target="workflow", status=self.wf_status_var)

    # ----- saved workflow management -----
    def _wf_populate_workflow_list(self) -> None:
        starters = [f"★ {name}" for name in starter_workflows()]
        saved = list_saved_workflows()
        self.wf_saved_combo["values"] = starters + saved
        if starters and not self.wf_saved_var.get():
            self.wf_saved_var.set(starters[0])

    def _wf_load_selected(self) -> None:
        choice = self.wf_saved_var.get().strip()
        if not choice:
            return
        try:
            if choice.startswith("★ "):
                workflow = starter_workflows()[choice[2:]]
            else:
                workflow = load_saved_workflow(choice)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Could not load workflow: {exc}")
            return
        self._wf_apply_workflow(workflow)
        self.wf_status_var.set(f"Loaded '{workflow.name}'. Review, scan, then simulate.")

    def _wf_apply_workflow(self, workflow: Workflow) -> None:
        self.wf_name_var.set(workflow.name)
        self.recursive_var.set(workflow.recursive)
        self.wf_source_list.delete(0, "end")
        for source in workflow.sources:
            self.wf_source_list.insert("end", source)
        self.wf_ignore_list.delete(0, "end")
        for ignore in workflow.ignore_dirs:
            self.wf_ignore_list.insert("end", ignore)
        self.workflow_stages = [Stage.from_dict(s.to_dict()) for s in workflow.stages]
        self._wf_redraw_stages()
        self._wf_refresh_yaml_and_preview()

    def _wf_save(self) -> None:
        workflow = self._wf_current_workflow()
        if not workflow.stages:
            messagebox.showinfo(APP_TITLE, "Add at least one stage before saving.")
            return
        try:
            path = save_workflow(workflow)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Could not save: {exc}")
            return
        self._wf_populate_workflow_list()
        self.wf_saved_var.set(workflow.name)
        self.wf_status_var.set(f"Saved workflow to {path}")

    def _wf_delete(self) -> None:
        choice = self.wf_saved_var.get().strip()
        if not choice or choice.startswith("★ "):
            messagebox.showinfo(APP_TITLE, "Pick one of your saved workflows to delete (starters can't be deleted).")
            return
        if not messagebox.askyesno(APP_TITLE, f"Delete saved workflow '{choice}'?"):
            return
        delete_saved_workflow(choice)
        self._wf_populate_workflow_list()
        self.wf_saved_var.set("")
        self.wf_status_var.set(f"Deleted '{choice}'.")

    # ----------------------------------------------------------------- #
    # File Intelligence tab
    # ----------------------------------------------------------------- #
    def _build_fileintel_tab(self, root: ttk.Frame) -> None:
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        bar = ttk.Frame(root, padding=(12, 10))
        bar.grid(row=0, column=0, sticky="ew")
        bar.columnconfigure(1, weight=1)
        bar.columnconfigure(4, weight=1)

        ttk.Label(bar, text="Folder").grid(row=0, column=0, sticky="w")
        ttk.Entry(bar, textvariable=self.fi_folder_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(bar, text="Choose", command=self._fi_choose_folder).grid(row=0, column=2, padx=3)
        ttk.Label(bar, text="FIS service").grid(row=0, column=3, sticky="e", padx=(16, 0))
        ttk.Entry(bar, textvariable=self.fi_url_var, width=24).grid(row=0, column=4, sticky="ew", padx=6)
        ttk.Button(bar, text="Check", command=self._fi_check_health).grid(row=0, column=5, padx=3)
        ttk.Button(bar, text="Scan files", command=self._fi_scan).grid(row=0, column=6, padx=3)

        proc = ttk.Frame(bar)
        proc.grid(row=1, column=0, columnspan=7, sticky="w", pady=(8, 0))
        ttk.Label(proc, text="Renaming process").pack(side="left")
        ttk.Combobox(
            proc,
            textvariable=self.fi_process_var,
            values=app_settings.RENAMING_PROCESSES,
            state="readonly",
            width=18,
        ).pack(side="left", padx=(4, 16))
        ttk.Label(proc, text="Auto-name at/above").pack(side="left")
        ttk.Spinbox(
            proc,
            from_=0,
            to=100,
            increment=5,
            width=4,
            textvariable=self.fi_threshold_var,
            command=self._fi_threshold_changed,
        ).pack(side="left", padx=(4, 2))
        ttk.Label(proc, text="% certainty — below that, a file goes to NLP / review.").pack(side="left")
        self.fi_process_var.trace_add("write", lambda *_: self._fi_process_changed())
        self.fi_threshold_var.trace_add("write", lambda *_: self._fi_threshold_changed())

        controls = ttk.Frame(root, padding=(12, 0))
        controls.grid(row=1, column=0, sticky="ew")
        ttk.Button(controls, text="Select all", command=lambda: self._fi_select("all")).pack(side="left")
        ttk.Button(controls, text="Select none", command=lambda: self._fi_select("none")).pack(side="left", padx=(4, 0))
        ttk.Button(controls, text="Select confident only", command=lambda: self._fi_select("confident")).pack(side="left", padx=(4, 0))
        ttk.Button(controls, text="Apply selected renames", command=self._fi_apply).pack(side="left", padx=(16, 0))
        ttk.Label(controls, text="(tick the box column to choose rows)").pack(side="left", padx=(8, 0))

        table = ttk.Frame(root, padding=(12, 8))
        table.grid(row=2, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)

        columns = ("check", "name", "location", "proposed", "confidence", "status", "source")
        self.fi_tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="none")
        self.fi_tree.heading("check", text="✓")
        self.fi_tree.heading("name", text="Current name")
        self.fi_tree.heading("location", text="Location")
        self.fi_tree.heading("proposed", text="Wants to rename to")
        self.fi_tree.heading("confidence", text="Certainty")
        self.fi_tree.heading("status", text="Status")
        self.fi_tree.heading("source", text="By")
        self.fi_tree.column("check", width=34, anchor="center", stretch=False)
        self.fi_tree.column("name", width=220)
        self.fi_tree.column("location", width=220)
        self.fi_tree.column("proposed", width=260)
        self.fi_tree.column("confidence", width=70, anchor="e", stretch=False)
        self.fi_tree.column("status", width=80, anchor="center", stretch=False)
        self.fi_tree.column("source", width=60, anchor="center", stretch=False)

        vsb = ttk.Scrollbar(table, orient="vertical", command=self.fi_tree.yview)
        self.fi_tree.configure(yscrollcommand=vsb.set)
        self.fi_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")

        # colour rows by certainty band, like the station would route them
        self.fi_tree.tag_configure("auto", background="#14361f", foreground="#cdeccd")     # high certainty
        self.fi_tree.tag_configure("pending", background="#3a3000", foreground="#f0e6b0")  # medium
        self.fi_tree.tag_configure("low", background="#3a1414", foreground="#f0bcbc")      # low / needs NLP
        self.fi_tree.tag_configure("offline", background="#2a2a2a", foreground="#cccccc")  # offline cleanup
        self.fi_tree.tag_configure("review", background="#4d3300", foreground="#ffd699")   # below threshold -> NLP
        self.fi_tree.bind("<Button-1>", self._fi_on_click)

        out = ttk.Frame(root, padding=(12, 0, 12, 8))
        out.grid(row=3, column=0, sticky="ew")
        out.columnconfigure(0, weight=1)
        ttk.Label(out, textvariable=self.fi_status_var).grid(row=0, column=0, sticky="w")
        fi_output = tk.Text(out, height=5, wrap="word")
        fi_output.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self.output_widgets["fileintel"] = fi_output

    def _fi_choose_folder(self) -> None:
        selected = filedialog.askdirectory(title="Choose folder for File Intelligence")
        if selected:
            self.fi_folder_var.set(selected)

    def _fi_client(self) -> "fileintel.FISClient":
        return fileintel.FISClient(self.fi_url_var.get().strip() or fileintel.FIS_DEFAULT_URL)

    def _fi_check_health(self) -> None:
        self.fi_status_var.set("Checking File Intelligence service...")
        self.update_idletasks()

        def worker() -> None:
            connected = self._fi_client().health()
            self.fi_queue.put(("health", connected))

        threading.Thread(target=worker, daemon=True).start()

    def _fi_scan(self) -> None:
        folder = self.fi_folder_var.get().strip()
        if not folder or not Path(folder).expanduser().exists():
            messagebox.showinfo(APP_TITLE, "Choose a folder that exists first.")
            return
        self.fi_tree.delete(*self.fi_tree.get_children())
        self.fi_rows.clear()
        self.fi_checked.clear()
        self.fi_status_var.set("Scanning... (File Intelligence reads each file; this can take a moment)")
        self._set_text(self.output_widgets["fileintel"], "")

        url = self.fi_url_var.get().strip() or fileintel.FIS_DEFAULT_URL
        process = self.fi_process_var.get()
        force_offline = process == "Offline cleanup"

        def worker() -> None:
            client = fileintel.FISClient(url)
            connected = False if force_offline else client.health()
            self.fi_queue.put(("health", connected))
            files = [
                p
                for p in sorted(Path(folder).expanduser().iterdir())
                if p.is_file()
                and not p.name.startswith(".")
                and not p.name.endswith(ledger.LEDGER_EXT)
                and p.name != ledger.FIS_META
            ]
            collected: List[Dict[str, Any]] = []
            for index, path in enumerate(files, 1):
                try:
                    if connected:
                        result = client.classify(str(path))
                        row = fileintel.row_from_fis(result, str(path))
                    else:
                        row = fileintel.offline_proposal(str(path))
                except Exception as exc:  # never let one file kill the scan
                    row = fileintel.offline_proposal(str(path))
                    row["error"] = str(exc)
                collected.append(row)
                self.fi_queue.put(("row", row))
                self.fi_queue.put(("progress", f"{index}/{len(files)} {path.name}"))

            # When real NLP ran, stamp the folder's UUID + NLP fingerprint on the paper.
            if connected:
                proposals = [r["proposed_name"] for r in collected if r["source"] == "fis" and r["proposed_name"]]
                fingerprint = ledger.nlp_fingerprint(proposals)
                try:
                    ledger.record_folder_fingerprint(folder, fingerprint, len(proposals), process)
                except Exception:
                    pass
                self.fi_queue.put(("fingerprint", {"uuid": ledger.folder_uuid(folder), "fp": fingerprint, "n": len(proposals)}))
            self.fi_queue.put(("scan_done", len(files)))

        threading.Thread(target=worker, daemon=True).start()

    def _fi_threshold(self) -> int:
        try:
            return max(0, min(100, int(float(self.fi_threshold_var.get()))))
        except (TypeError, ValueError):
            return self.settings.get("nlp_threshold", 50)

    def _fi_band(self, row: Dict[str, Any], threshold: int) -> str:
        """Below the user's threshold a real FIS proposal is flagged for NLP/review."""
        if row["source"] == "fis" and row["proposed_name"] and row["confidence"] < threshold:
            return "review"
        return fileintel.confidence_band(row["status"], row["confidence"])

    def _fi_status_label(self, row: Dict[str, Any], threshold: int) -> str:
        if row["source"] == "fis" and row["proposed_name"] and row["confidence"] < threshold:
            return "-> NLP"
        return row["status"]

    def _fi_insert_row(self, row: Dict[str, Any]) -> None:
        threshold = self._fi_threshold()
        band = self._fi_band(row, threshold)
        conf = "—" if row["source"] == "offline" else f"{row['confidence']:.0f}"
        iid = self.fi_tree.insert(
            "",
            "end",
            values=(
                "☐",
                row["original_name"],
                str(Path(row["file_path"]).parent),
                row["proposed_name"],
                conf,
                self._fi_status_label(row, threshold),
                row["source"].upper(),
            ),
            tags=(band,),
        )
        row["_iid"] = iid
        self.fi_rows.append(row)

    def _fi_recolor(self) -> None:
        threshold = self._fi_threshold()
        for row in self.fi_rows:
            iid = row.get("_iid")
            if not iid:
                continue
            self.fi_tree.item(iid, tags=(self._fi_band(row, threshold),))
            self.fi_tree.set(iid, "status", self._fi_status_label(row, threshold))

    def _fi_threshold_changed(self) -> None:
        self.settings = app_settings.save_settings({"nlp_threshold": self._fi_threshold()})
        if hasattr(self, "set_threshold_var"):
            self.set_threshold_var.set(str(self.settings["nlp_threshold"]))
        self._fi_recolor()

    def _fi_process_changed(self) -> None:
        self.settings = app_settings.save_settings({"renaming_process": self.fi_process_var.get()})

    def _fi_on_click(self, event: tk.Event) -> None:
        if self.fi_tree.identify_region(event.x, event.y) != "cell":
            return
        if self.fi_tree.identify_column(event.x) != "#1":  # only the check column
            return
        iid = self.fi_tree.identify_row(event.y)
        if not iid:
            return
        self._fi_toggle(iid)

    def _fi_toggle(self, iid: str, force: Optional[bool] = None) -> None:
        checked = iid in self.fi_checked if force is None else not force
        if checked:
            self.fi_checked.discard(iid)
            self.fi_tree.set(iid, "check", "☐")
        else:
            self.fi_checked.add(iid)
            self.fi_tree.set(iid, "check", "☑")

    def _fi_select(self, mode: str) -> None:
        for row in self.fi_rows:
            iid = row["_iid"]
            if mode == "all":
                want = True
            elif mode == "none":
                want = False
            else:  # confident: real FIS proposals at/above your threshold
                want = (
                    row["source"] == "fis"
                    and bool(row["proposed_name"])
                    and row["confidence"] >= self._fi_threshold()
                )
            if want:
                self.fi_checked.add(iid)
                self.fi_tree.set(iid, "check", "☑")
            else:
                self.fi_checked.discard(iid)
                self.fi_tree.set(iid, "check", "☐")

    # TODO(undo): add an "Undo last apply" button. ~20-30 min of work.
    #   Why: Apply renames real files; an undo makes that button safe to press.
    #   How: when this method renames a file, write a ledger event recording the
    #        exact old path -> new path (a "batch_id" = the apply timestamp) via
    #        ledger.LedgerWriter, instead of relying on the background watcher
    #        being on. Then "Undo last apply" reads the most recent batch_id from
    #        the master ledger and reverses each move (new path -> old path),
    #        skipping any whose source no longer exists. The ledger already
    #        stores both ends of every move, so the data model is ready.
    #   Same pattern can give Quick Sort / Workflow runs an undo later.
    def _fi_apply(self) -> None:
        selected = [r for r in self.fi_rows if r["_iid"] in self.fi_checked]
        if not selected:
            messagebox.showinfo(APP_TITLE, "Tick at least one row's box first.")
            return
        offline = any(r["source"] == "offline" for r in selected)
        note = (
            "\n\nNote: some rows are OFFLINE cleanups (File Intelligence was not "
            "reachable). Those rename on disk only — no learning, no database."
            if offline
            else ""
        )
        if not messagebox.askyesno(
            APP_TITLE,
            f"Rename {len(selected)} file(s) to the proposed names?{note}",
        ):
            return
        self.fi_status_var.set("Applying renames...")
        url = self.fi_url_var.get().strip() or fileintel.FIS_DEFAULT_URL

        def worker() -> None:
            client = fileintel.FISClient(url)
            connected = client.health()
            done = 0
            for row in selected:
                name = row["original_name"]
                try:
                    if connected and row["source"] == "fis" and row.get("file_id") is not None:
                        resp = client.approve(row["file_id"])
                        new_name = resp.get("new_name", row["proposed_name"])
                        self.fi_queue.put(("applied", f"FIS renamed: {name} -> {new_name}"))
                    else:
                        new_name = fileintel.apply_local_rename(row["file_path"], row["proposed_name"])
                        if new_name:
                            self.fi_queue.put(("applied", f"Offline renamed: {name} -> {new_name}"))
                        else:
                            self.fi_queue.put(("applied", f"Skipped (missing/empty): {name}"))
                    done += 1
                except Exception as exc:
                    self.fi_queue.put(("applied", f"FAILED {name}: {exc}"))
            self.fi_queue.put(("apply_done", done))

        threading.Thread(target=worker, daemon=True).start()

    def _fi_drain(self) -> None:
        try:
            while True:
                kind, payload = self.fi_queue.get_nowait()
                if kind == "health":
                    self.fi_connected = bool(payload)
                    if self.fi_connected:
                        self.fi_status_var.set(f"Connected to File Intelligence at {self.fi_url_var.get().strip()}.")
                    else:
                        self.fi_status_var.set(
                            "File Intelligence not reachable — using offline name cleanup. "
                            "Start it with: python -m fis api  (in the file-intelligence station)."
                        )
                elif kind == "row":
                    self._fi_insert_row(payload)
                elif kind == "progress":
                    self.fi_status_var.set(f"Scanning... {payload}")
                elif kind == "fingerprint":
                    self._append_text(
                        self.output_widgets["fileintel"],
                        f"Folder UUID: {payload['uuid']}\n"
                        f"NLP fingerprint ({payload['n']} files): {payload['fp']}\n"
                        f"(stamped on this folder's .orgledger paper)\n",
                    )
                elif kind == "scan_done":
                    src = "File Intelligence" if self.fi_connected else "offline cleanup"
                    self.fi_status_var.set(f"Scanned {payload} file(s) via {src}. Tick rows, then Apply.")
                elif kind == "applied":
                    self._append_text(self.output_widgets["fileintel"], payload + "\n")
                elif kind == "apply_done":
                    self.fi_status_var.set(f"Applied {payload} rename(s). Re-scan to refresh the list.")
        except queue.Empty:
            pass
        self.after(150, self._fi_drain)

    # ----------------------------------------------------------------- #
    # History (ledger) tab
    # ----------------------------------------------------------------- #
    def _build_history_tab(self, root: ttk.Frame) -> None:
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        intro = ttk.Label(
            root,
            padding=(12, 10),
            text=(
                "Records every new file, rename, move, and delete in the folders below to a "
                "plain-text .orgledger logbook (open it in Notepad++). One master timeline "
                "aggregates them all. The organizer never moves .orgledger files."
            ),
            wraplength=1180,
            justify="left",
        )
        intro.grid(row=0, column=0, sticky="ew")

        top = ttk.Frame(root, padding=(12, 0))
        top.grid(row=1, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)

        roots_frame = ttk.LabelFrame(top, text="Folders to watch", padding=8)
        roots_frame.grid(row=0, column=0, sticky="ew")
        roots_frame.columnconfigure(0, weight=1)
        self.hist_roots_list = tk.Listbox(roots_frame, height=3)
        self.hist_roots_list.grid(row=0, column=0, sticky="ew")
        for r in ledger.default_roots():
            self.hist_roots_list.insert("end", r)
        rbtns = ttk.Frame(roots_frame)
        rbtns.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        ttk.Button(rbtns, text="Add", width=8, command=self._hist_add_root).pack(fill="x")
        ttk.Button(rbtns, text="Remove", width=8, command=self._hist_remove_root).pack(fill="x", pady=(4, 0))

        ctrl = ttk.Frame(top, padding=(0, 8))
        ctrl.grid(row=1, column=0, sticky="ew")
        ttk.Label(ctrl, text="Check every (sec)").pack(side="left")
        ttk.Entry(ctrl, textvariable=self.hist_interval_var, width=5).pack(side="left", padx=(4, 12))
        self.hist_start_btn = ttk.Button(ctrl, text="Start watching", command=self._hist_start)
        self.hist_start_btn.pack(side="left")
        self.hist_stop_btn = ttk.Button(ctrl, text="Stop", command=self._hist_stop, state="disabled")
        self.hist_stop_btn.pack(side="left", padx=(4, 12))
        ttk.Button(ctrl, text="Run at login", command=self._hist_install_startup).pack(side="left")
        ttk.Button(ctrl, text="Remove from login", command=self._hist_uninstall_startup).pack(side="left", padx=(4, 12))
        ttk.Button(ctrl, text="Open ledger", command=self._hist_open_ledger).pack(side="left")
        ttk.Button(ctrl, text="Refresh", command=self._hist_refresh).pack(side="left", padx=(4, 0))

        table = ttk.Frame(root, padding=(12, 0, 12, 4))
        table.grid(row=2, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ("ts", "event", "file", "from", "to", "certain")
        self.hist_tree = ttk.Treeview(table, columns=columns, show="headings")
        for col, text, width, anchor in (
            ("ts", "When (UTC)", 150, "w"),
            ("event", "Event", 70, "center"),
            ("file", "File", 220, "w"),
            ("from", "From", 240, "w"),
            ("to", "To", 240, "w"),
            ("certain", "Sure?", 60, "center"),
        ):
            self.hist_tree.heading(col, text=text)
            self.hist_tree.column(col, width=width, anchor=anchor)
        vsb = ttk.Scrollbar(table, orient="vertical", command=self.hist_tree.yview)
        self.hist_tree.configure(yscrollcommand=vsb.set)
        self.hist_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self.hist_tree.tag_configure("inferred", background="#3a3000", foreground="#f0e6b0")
        self.hist_tree.tag_configure("delete", background="#3a1414", foreground="#f0bcbc")

        ttk.Label(root, textvariable=self.hist_status_var, padding=(12, 0, 12, 8)).grid(row=3, column=0, sticky="w")

        self._hist_refresh()
        self.after(2500, self._hist_auto_refresh)

    def _hist_roots(self) -> List[str]:
        return list(self.hist_roots_list.get(0, "end"))

    def _hist_add_root(self) -> None:
        selected = filedialog.askdirectory(title="Choose a folder to watch")
        if selected and selected not in self._hist_roots():
            self.hist_roots_list.insert("end", selected)

    def _hist_remove_root(self) -> None:
        for index in reversed(self.hist_roots_list.curselection()):
            self.hist_roots_list.delete(index)

    def _hist_interval(self) -> float:
        try:
            return max(1.0, float(self.hist_interval_var.get()))
        except ValueError:
            return ledger.DEFAULT_INTERVAL

    def _hist_start(self) -> None:
        roots = self._hist_roots()
        if not roots:
            messagebox.showinfo(APP_TITLE, "Add at least one folder to watch.")
            return
        if self.hist_watcher_thread and self.hist_watcher_thread.is_alive():
            return
        self.hist_stop_event = threading.Event()
        watcher = ledger.LedgerWatcher(roots, interval=self._hist_interval())

        def run() -> None:
            watcher.run_forever(stop_event=self.hist_stop_event)

        self.hist_watcher_thread = threading.Thread(target=run, daemon=True)
        self.hist_watcher_thread.start()
        self.hist_start_btn.configure(state="disabled")
        self.hist_stop_btn.configure(state="normal")
        self.hist_status_var.set(
            f"Watching {len(roots)} folder(s) while this window is open. "
            "Use 'Run at login' for always-on."
        )

    def _hist_stop(self) -> None:
        if self.hist_stop_event:
            self.hist_stop_event.set()
        self.hist_start_btn.configure(state="normal")
        self.hist_stop_btn.configure(state="disabled")
        self.hist_status_var.set("History watcher stopped (in-app). Login watcher, if installed, still runs.")

    def _hist_install_startup(self) -> None:
        roots = self._hist_roots()
        if not roots:
            messagebox.showinfo(APP_TITLE, "Add at least one folder to watch.")
            return
        try:
            bat = ledger.install_startup(roots, self._hist_interval(), python_exe=sys.executable)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Could not install startup watcher: {exc}")
            return
        self.hist_status_var.set(f"Always-on watcher installed at login: {bat}")
        messagebox.showinfo(APP_TITLE, f"It will start watching automatically each time you log in.\n\n{bat}")

    def _hist_uninstall_startup(self) -> None:
        removed = ledger.uninstall_startup()
        self.hist_status_var.set("Removed from login startup." if removed else "No login watcher was installed.")

    def _hist_open_ledger(self) -> None:
        ledger.open_in_editor(ledger.master_ledger_path())

    def _hist_refresh(self) -> None:
        events = ledger.read_events(ledger.master_ledger_path(), limit=500)
        self.hist_tree.delete(*self.hist_tree.get_children())
        for ev in reversed(events):  # newest first
            tags = ()
            if ev.get("event") == "delete":
                tags = ("delete",)
            elif not ev.get("certain", True):
                tags = ("inferred",)
            self.hist_tree.insert(
                "",
                "end",
                values=(
                    ev.get("ts", ""),
                    ev.get("event", ""),
                    ev.get("new_name") or ev.get("file", ""),
                    ev.get("from") or "",
                    ev.get("to") or "",
                    "yes" if ev.get("certain", True) else "guess",
                ),
                tags=tags,
            )

    def _hist_auto_refresh(self) -> None:
        if self.hist_watcher_thread and self.hist_watcher_thread.is_alive():
            self._hist_refresh()
        self.after(2500, self._hist_auto_refresh)

    # ----------------------------------------------------------------- #
    # Settings tab
    # ----------------------------------------------------------------- #
    def _build_settings_tab(self, root: ttk.Frame) -> None:
        self.set_threshold_var = tk.StringVar(value=str(self.settings["nlp_threshold"]))
        self.set_autoapply_var = tk.StringVar(value=str(self.settings["auto_apply_threshold"]))
        self.set_process_var = tk.StringVar(value=self.settings["renaming_process"])
        self.set_status_var = tk.StringVar(value=f"Settings file: {app_settings.settings_path()}")

        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="Renaming settings", font=("", 11, "bold")).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(
            frame,
            wraplength=760,
            justify="left",
            text=(
                "These control how the File Intelligence tab names files. The NLP threshold is the "
                "saving grace: anything the engine is less sure about than this gets flagged to go to "
                "NLP / review instead of being auto-named. Lower it (e.g. to 30) if too much is being "
                "held back; raise it if you want only very confident names applied."
            ),
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 14))

        ttk.Label(frame, text="NLP / review threshold (%)").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Spinbox(frame, from_=0, to=100, increment=5, width=6, textvariable=self.set_threshold_var).grid(row=2, column=1, sticky="w", pady=4)
        ttk.Label(frame, text="Below this certainty -> goes to NLP / review.").grid(row=2, column=2, sticky="w", padx=(8, 0))

        ttk.Label(frame, text="Auto-apply threshold (%)").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Spinbox(frame, from_=0, to=100, increment=5, width=6, textvariable=self.set_autoapply_var).grid(row=3, column=1, sticky="w", pady=4)
        ttk.Label(frame, text="At/above this, a name is considered safe to apply.").grid(row=3, column=2, sticky="w", padx=(8, 0))

        ttk.Label(frame, text="Default renaming process").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Combobox(frame, textvariable=self.set_process_var, values=app_settings.RENAMING_PROCESSES, state="readonly", width=18).grid(row=4, column=1, columnspan=2, sticky="w", pady=4)

        ttk.Button(frame, text="Save settings", command=self._settings_save).grid(row=5, column=0, sticky="w", pady=(14, 6))
        ttk.Label(frame, textvariable=self.set_status_var).grid(row=6, column=0, columnspan=3, sticky="w")

    def _settings_save(self) -> None:
        try:
            updates = {
                "nlp_threshold": int(float(self.set_threshold_var.get())),
                "auto_apply_threshold": int(float(self.set_autoapply_var.get())),
                "renaming_process": self.set_process_var.get(),
            }
        except (TypeError, ValueError):
            messagebox.showerror(APP_TITLE, "Thresholds must be numbers between 0 and 100.")
            return
        self.settings = app_settings.save_settings(updates)
        # reflect saved values back into both tabs
        self.set_threshold_var.set(str(self.settings["nlp_threshold"]))
        self.set_autoapply_var.set(str(self.settings["auto_apply_threshold"]))
        self.fi_threshold_var.set(str(self.settings["nlp_threshold"]))
        self.fi_process_var.set(self.settings["renaming_process"])
        self._fi_recolor()
        self.set_status_var.set(f"Saved. Settings file: {app_settings.settings_path()}")

    # ----------------------------------------------------------------- #
    # Shared run machinery
    # ----------------------------------------------------------------- #
    def _start_run(self, config: Dict[str, Any], simulate: bool, target: str, status: tk.StringVar) -> None:
        if not simulate:
            ok = messagebox.askyesno(
                APP_TITLE,
                "This will move or copy files for real. Run simulation first unless you are sure.\n\nContinue?",
            )
            if not ok:
                return
        yaml_text = dump_yaml(config)
        self._set_text(self.yaml_widgets[target], yaml_text)
        self._set_text(self.output_widgets[target], "")
        status.set("Running simulation..." if simulate else "Organizing...")
        thread = threading.Thread(target=self._run_worker, args=(yaml_text, simulate, target), daemon=True)
        thread.start()

    def _run_worker(self, yaml_text: str, simulate: bool, target: str) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as tmp:
            tmp.write(yaml_text)
            config_path = tmp.name
        command = [
            sys.executable,
            "-m",
            "organize",
            "sim" if simulate else "run",
            "-F",
            "jsonl",
            config_path,
        ]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.run(
                command,
                cwd=str(Path(__file__).resolve().parents[1]),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            output = proc.stdout
            if proc.stderr:
                output += "\n[stderr]\n" + proc.stderr
            output += f"\n[exit code {proc.returncode}]\n"
            self.output_queue.put((target, output))
        except Exception as exc:
            self.output_queue.put((target, f"{exc}\n"))
        finally:
            try:
                Path(config_path).unlink()
            except OSError:
                pass

    def _drain_output_queue(self) -> None:
        try:
            while True:
                target, output = self.output_queue.get_nowait()
                widget = self.output_widgets.get(target)
                if widget is not None:
                    self._append_text(widget, output)
                if target == "quick":
                    self.status_var.set("Run finished. Review output before changing anything else.")
                    self._build_preview()
                else:
                    self.wf_status_var.set("Run finished. Review output before changing anything else.")
                    self._wf_refresh_yaml_and_preview()
        except queue.Empty:
            pass
        self.after(150, self._drain_output_queue)

    @staticmethod
    def _set_text(widget: tk.Text, value: str) -> None:
        widget.delete("1.0", "end")
        widget.insert("1.0", value)

    @staticmethod
    def _append_text(widget: tk.Text, value: str) -> None:
        widget.insert("end", value)
        widget.see("end")


def _ask_string(parent: tk.Misc, title: str, prompt: str) -> str:
    """Tiny modal text prompt (avoids importing simpledialog at module load)."""
    from tkinter import simpledialog

    return simpledialog.askstring(title, prompt, parent=parent) or ""


def _self_test() -> None:
    # Quick Sort modes still build
    for mode in ["Type", "Extension", "Date", "Alphabet", "Size", "Custom", "Rules"]:
        config = build_rule_config(
            source_paths=[str(Path.cwd())],
            destination=str(Path.cwd() / "_organized"),
            mode=mode,
            recursive=False,
            apply_rules=True,
            rule_mode="AND",
            custom_rules=[RuleRow("Extension", "contains", "xlsx", "Excel")] if mode in {"Custom", "Rules"} else [],
            date_basis="Modified",
        )
        print(f"OK quick {mode}: {len(config['rules'])} rule(s)")

    # Workflow with ignore folders, multi-stage, custom extensions
    workflow = Workflow(
        name="self-test",
        sources=[str(Path.cwd())],
        ignore_dirs=["node_modules", "_archive"],
        recursive=True,
        stages=[
            Stage("Excel", list(EXTENSION_GROUPS["Excel"]), "", str(Path.cwd() / "out" / "Excel")),
            Stage("Reports", ["pdf"], "report", str(Path.cwd() / "out" / "Reports")),
        ],
    )
    config = build_workflow_config(workflow)
    text = dump_yaml(config)
    assert "exclude_dirs" in text, "ignore folders missing from config"
    assert "node_modules" in text
    assert config["rules"][0]["filters"][0]["extension"] == EXTENSION_GROUPS["Excel"]
    print(f"OK workflow: {len(config['rules'])} stage rule(s), ignore-dirs wired")

    # Starters round-trip through to_dict/from_dict
    for name, wf in starter_workflows().items():
        restored = Workflow.from_dict(wf.to_dict())
        build_workflow_config(restored)
        print(f"OK starter '{name}': {len(restored.stages)} stage(s)")

    # File Intelligence helpers
    off = fileintel.offline_proposal(str(Path.cwd() / "My Big Report (final).PDF"))
    assert off["proposed_name"] == "my_big_report_final.pdf", off["proposed_name"]
    assert off["source"] == "offline" and off["confidence"] == 0.0
    fis_row = fileintel.row_from_fis(
        {"original_name": "x.pdf", "proposed_name": "tax_FIN.AUDIT_42.pdf", "confidence": 91.0, "status": "auto", "file_id": 7},
        str(Path.cwd() / "x.pdf"),
    )
    assert fis_row["file_id"] == 7 and fileintel.confidence_band(fis_row["status"], fis_row["confidence"]) == "auto"
    assert fileintel.confidence_band("pending", 60) == "pending"
    assert fileintel.confidence_band("kickout", 20) == "low"
    assert fileintel.FISClient("http://localhost:8420/").base == "http://localhost:8420"
    print("OK fileintel: offline cleanup, FIS row mapping, certainty bands")

    # Settings: clamp + normalize the user-controlled NLP threshold
    assert app_settings._normalize({"nlp_threshold": 250})["nlp_threshold"] == 100
    assert app_settings._normalize({"nlp_threshold": "30"})["nlp_threshold"] == 30
    assert app_settings._normalize({"renaming_process": "bogus"})["renaming_process"] == "File Intelligence"
    # below-threshold FIS rows route to NLP/review; at/above pass through
    low = fileintel.row_from_fis({"proposed_name": "x_FIN_3.pdf", "confidence": 22.0, "status": "kickout", "file_id": 3}, "x.pdf")
    assert low["confidence"] < 30 and fileintel.confidence_band(low["status"], low["confidence"]) == "low"
    print("OK settings: threshold clamp + NLP-review routing")


def main() -> None:
    if "--self-test" in sys.argv:
        _self_test()
        return
    app = OrganizeGui()
    app.mainloop()


if __name__ == "__main__":
    main()
