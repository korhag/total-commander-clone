"""
Waypane - Library Manager
Handles libraries, their roots, named fields, and the folder values
used to filter the active library. A hidden marker in each root lets
the same folder be found again when a drive letter or mount point changes.
"""

import copy
import json
import os
import string
import unicodedata
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import NamedTuple

from app_version import APP_VERSION


# ------------------------------------------------------------
# Constants
# ------------------------------------------------------------
LIBRARY_MARKER_FILENAME = ".tcc_library_root.json"
LIBRARY_MARKER_VERSION = 1
LIBRARY_FILE_FORMAT = "tcc-library"
LIBRARY_FILE_VERSION = 1


# ------------------------------------------------------------
# Function: foldText
# Purpose: Compare and search text so Turkish letters match.
#          "İstanbul" matches "istanbul", and "IŞIK" matches "ışık".
#          The stored spelling is never changed.
# ------------------------------------------------------------
def foldText(text):
    if text is None:
        return ""
    folded = unicodedata.normalize("NFC", str(text))
    folded = folded.replace("İ", "i").replace("I", "i").replace("ı", "i")
    return folded.casefold()


# ------------------------------------------------------------
# Function: normalizePath
# Purpose: One comparable form of a filesystem path.
# ------------------------------------------------------------
def displayPath(path):
    return os.path.normpath(os.path.abspath(path)) if path else ""


def valueKey(value):
    return foldText(" ".join(str(value).split()))


def normalizePath(path):
    if not path:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


# ------------------------------------------------------------
# Function: isPathInsideRoot
# Purpose: True when path is the root or a folder inside it.
# ------------------------------------------------------------
def isPathInsideRoot(path, root_path):
    norm_path = normalizePath(path)
    norm_root = normalizePath(root_path)
    if not norm_path or not norm_root:
        return False
    try:
        return os.path.commonpath([norm_path, norm_root]) == norm_root
    except ValueError:
        return False


# ------------------------------------------------------------
# Function: storeRelativePath
# Purpose: Store a folder's place inside a root with "/" so a
#          library file works on Windows and Linux.
# ------------------------------------------------------------
def storeRelativePath(relative_path):
    rel = (relative_path or "").replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.strip("/")
    if rel == ".":
        return ""
    return rel


# ------------------------------------------------------------
# Function: buildFolderKey
# Purpose: Stable key for one folder inside one library root.
# ------------------------------------------------------------
def buildFolderKey(library_id, root_id, relative_path):
    relative = storeRelativePath(os.path.normcase(storeRelativePath(relative_path)))
    return f"{library_id}:{root_id}:{relative}"


# ------------------------------------------------------------
# Function: joinRoot
# Purpose: Build an absolute folder path from a root and a
#          stored relative path.
# ------------------------------------------------------------
def joinRoot(root_path, relative_path):
    rel = storeRelativePath(relative_path)
    if not root_path:
        return ""
    if not rel:
        return displayPath(root_path)
    path = displayPath(os.path.join(root_path, *rel.split("/")))
    return path if isPathInsideRoot(path, root_path) else ""


# ------------------------------------------------------------
# Function: matchesFolderFilters
# Purpose: Several terms in one field match when any term is
#          found inside any value. Several fields match only
#          when every field matches.
# ------------------------------------------------------------
def matchesFolderFilters(field_map, filters, exact=None):
    """Checked keys and substring terms are alternatives within each field."""
    exact = exact or {}
    filters = filters or {}
    for field_id in filters.keys() | exact.keys():
        keys = exact.get(field_id)
        usable = [term for term in filters.get(field_id) or [] if str(term).strip()]
        if not keys and not usable:
            continue
        values = (field_map or {}).get(field_id, [])
        if keys and any(valueKey(v) in keys for v in values):
            continue
        if not any(_termMatchesAny(term, values) for term in usable):
            return False
    return True


# ------------------------------------------------------------
# Function: sharedFieldValues
# Purpose: Values that every folder has for the same field.
#          Spelling comes from the first folder. Comparison uses
#          foldText, so "İstanbul" and "istanbul" count as one.
# ------------------------------------------------------------
def sharedFieldValues(field_maps):
    maps = [item if isinstance(item, dict) else {} for item in (field_maps or [])]
    if not maps:
        return {}
    shared_ids = set(maps[0].keys())
    for other in maps[1:]:
        shared_ids &= set(other.keys())
    result = {}
    for field_id in maps[0]:
        if field_id not in shared_ids:
            continue
        kept = []
        seen = set()
        for value in maps[0].get(field_id) or []:
            folded = foldText(value)
            if not folded or folded in seen:
                continue
            if not all(
                any(foldText(item) == folded for item in (other.get(field_id) or []))
                for other in maps[1:]
            ):
                continue
            seen.add(folded)
            kept.append(value)
        if kept:
            result[field_id] = kept
    return result


# ------------------------------------------------------------
# Function: mergeFieldEdits
# Purpose: Apply a shared-value edit to one folder. Added values
#          are appended. Removed shared values are dropped.
#          Values that were not shared stay, in their old order.
#          A field that was shared and is missing afterwards has
#          its shared values removed.
# ------------------------------------------------------------
def mergeFieldEdits(existing, before, after):
    existing = existing if isinstance(existing, dict) else {}
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    field_ids = []
    seen_ids = set()
    for source in (existing, before, after):
        for field_id in source:
            if field_id in seen_ids:
                continue
            seen_ids.add(field_id)
            field_ids.append(field_id)

    result = {}
    for field_id in field_ids:
        before_values = list(before.get(field_id) or []) if field_id in before else []
        if field_id in before and field_id not in after:
            removed = {foldText(value) for value in before_values if foldText(value)}
            added = []
        else:
            after_values = list(after.get(field_id) or []) if field_id in after else []
            before_folded = {foldText(value) for value in before_values if foldText(value)}
            after_folded = {foldText(value) for value in after_values if foldText(value)}
            removed = before_folded - after_folded
            added = []
            added_seen = set()
            for value in after_values:
                folded = foldText(value)
                if not folded or folded in before_folded or folded in added_seen:
                    continue
                added_seen.add(folded)
                added.append(value)

        kept = []
        kept_seen = set()
        for value in existing.get(field_id) or []:
            folded = foldText(value)
            if not folded or folded in removed or folded in kept_seen:
                continue
            kept_seen.add(folded)
            kept.append(value)
        for value in added:
            folded = foldText(value)
            if not folded or folded in kept_seen:
                continue
            kept_seen.add(folded)
            kept.append(value)
        if kept:
            result[field_id] = kept
    return result


# ------------------------------------------------------------
# Function: _termMatchesAny
# Purpose: True when the folded term is part of any value.
# ------------------------------------------------------------
def _termMatchesAny(term, values):
    needle = foldText(term)
    if not needle:
        return False
    return any(needle in foldText(value) for value in values)


# ------------------------------------------------------------
# Function: _cleanValues
# Purpose: Trim values, drop blanks, and keep the first spelling
#          when two values match under foldText.
# ------------------------------------------------------------
def _cleanValues(values):
    cleaned = []
    seen = set()
    for raw in values or []:
        value = str(raw).strip()
        if not value:
            continue
        key = foldText(value)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(value)
    return cleaned


# ------------------------------------------------------------
# Function: setHiddenFile
# Purpose: Mark a marker file hidden on Windows.
# ------------------------------------------------------------
def setHiddenFile(path):
    if os.name != "nt" or not path:
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)
    except Exception:
        pass


# ------------------------------------------------------------
# Function: readLibraryMarker
# Purpose: Read the marker file from a candidate root folder.
# ------------------------------------------------------------
def readLibraryMarker(root_path):
    marker_path = os.path.join(root_path, LIBRARY_MARKER_FILENAME)
    if not os.path.isfile(marker_path):
        return None
    try:
        with open(marker_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (IOError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


class RootCheck(NamedTuple):
    path: str
    state: str


def checkRoot(path, library_id, root_id):
    """Reachability is independent of marker identity. Never write during a check."""
    if not path or not os.path.isdir(path):
        return RootCheck("", "offline")
    marker = readLibraryMarker(path)
    if marker is None:
        state = "unverified"
    elif (marker.get("library_id"), marker.get("root_id")) == (library_id, root_id):
        state = "connected"
    else:
        state = "conflict"
    return RootCheck(path, state)


# ------------------------------------------------------------
# Function: findMarkerDirectories
# Purpose: Breadth-first search for marker files under a base path.
# ------------------------------------------------------------
def findMarkerDirectories(base_path, max_depth=2, max_directories=250, cancel_check=None):
    if not base_path or not os.path.isdir(base_path):
        return []

    results = []
    queue = deque([(base_path, 0)])
    seen = set()

    while queue and len(seen) < max_directories:
        if cancel_check and cancel_check():
            break
        current_path, depth = queue.popleft()
        norm_current = normalizePath(current_path)
        if norm_current in seen:
            continue
        seen.add(norm_current)

        marker = readLibraryMarker(current_path)
        if marker:
            results.append((current_path, marker))

        if depth >= max_depth:
            continue

        try:
            with os.scandir(current_path) as entries:
                for entry in entries:
                    if cancel_check and cancel_check():
                        return results
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    name = entry.name
                    if name.startswith("$RECYCLE") or name in ("System Volume Information",):
                        continue
                    queue.append((entry.path, depth + 1))
        except OSError:
            continue

    return results


# ------------------------------------------------------------
# Class: LibraryManager
# Purpose: Save libraries, roots, fields, and folder values, and
#          find roots again from their marker files.
# ------------------------------------------------------------
class LibraryManager:

    # --------------------------------------------------------
    # Method: __init__
    # Purpose: Keep a settings store and turn old tags into fields.
    # --------------------------------------------------------
    def __init__(self, settings_manager):
        self._settings = settings_manager
        self._migrateLegacyTags()
        self.initializeValues()

    def initializeValues(self):
        """Seed older profiles before deleting or changing any assignments."""
        by_library = {}
        for record in self.getFolderTags().values():
            if isinstance(record, dict):
                by_library.setdefault(record.get("library_id"), []).append(record)
        for library in self.getLibraries():
            if isinstance(library, dict) and library.get("id"):
                self._seedValues(library, by_library.get(library["id"], []))

    @staticmethod
    def _seedValues(library, records):
        choices = {f["id"]: {} for f in library.setdefault("fields", [])}
        for field in library["fields"]:
            for value in field.get("values") or []:
                if isinstance(value, str) and value.strip():
                    choices[field["id"]].setdefault(valueKey(value), value.strip())
        for record in records:
            for fid, values in (record.get("fields") or {}).items():
                if fid in choices:
                    for value in values:
                        choices[fid].setdefault(valueKey(value), value)
        for field in library["fields"]:
            field["values"] = list(choices[field["id"]].values())

    def _localRoots(self):
        return self._settings.getState("local_library_roots", {}) if hasattr(self._settings, "getState") else {}

    def _commit(self, libraries, tags, *, confirm=None, replacing=None):
        if hasattr(self._settings, "commitLibraryState"):
            local = {}
            saved = self._localRoots()
            for library in libraries:
                lid = library["id"]
                for root in library.get("roots", []):
                    rid, path = root["id"], normalizePath(root.get("path"))
                    if path and ((lid, rid) == confirm or
                                 (lid != replacing and saved.get(lid, {}).get(rid) == path)):
                        local.setdefault(lid, {})[rid] = path
            return self._settings.commitLibraryState(libraries, tags, local)
        self._settings.setLibraries(libraries)
        self._settings.setFolderTags(tags)
        return self._settings.saveState() is not False

    def valueIndex(self, library_id):
        """Ordered value lists and distinct folder counts, including offline roots."""
        library = self._findLibrary(library_id) or {}
        counts = {f["id"]: {} for f in library.get("fields", [])}
        for record in self.getFolderTags().values():
            if not isinstance(record, dict) or record.get("library_id") != library_id:
                continue
            for fid, values in record.get("fields", {}).items():
                if fid in counts:
                    for key in {valueKey(v) for v in values}:
                        counts[fid][key] = counts[fid].get(key, 0) + 1
        result = {}
        for field in library.get("fields", []):
            usage = counts[field["id"]]
            result[field["id"]] = sorted(field.get("values", []),
                key=lambda v: (-usage.get(valueKey(v), 0), foldText(v)))
        return result, counts

    def removeUnusedValue(self, library_id, field_id, value):
        _, counts = self.valueIndex(library_id)
        if counts.get(field_id, {}).get(valueKey(value)):
            return False
        libraries = copy.deepcopy(self.getLibraries())
        for library in libraries:
            if library["id"] == library_id:
                for field in library["fields"]:
                    if field["id"] == field_id and value in field.get("values", []):
                        field["values"].remove(value)
                        return self._commit(libraries, self.getFolderTags())
        return False

    # --------------------------------------------------------
    # Method: getLibraries
    # --------------------------------------------------------
    def getLibraries(self):
        return self._settings.getLibraries()

    # --------------------------------------------------------
    # Method: getFolderTags
    # Purpose: Folder records still live under this settings key.
    # --------------------------------------------------------
    def getFolderTags(self):
        return self._settings.getFolderTags()

    # --------------------------------------------------------
    # Method: getSavedFilters
    # --------------------------------------------------------
    def getSavedFilters(self):
        return self._settings.getSavedLibraryFilters()

    # --------------------------------------------------------
    # Method: _saveLibraries / _saveFolderTags
    # Purpose: Store and write state.json right away so library
    #          edits survive a crash before a clean exit.
    # --------------------------------------------------------
    def _saveLibraries(self, libraries):
        self._settings.setLibraries(libraries)
        self._settings.saveState()

    def _saveFolderTags(self, folder_tags):
        self._settings.setFolderTags(folder_tags)
        self._settings.saveState()

    # --------------------------------------------------------
    # Method: createLibrary
    # Purpose: Add an empty library. Roots and fields come later.
    # --------------------------------------------------------
    def createLibrary(self, name, description=""):
        name = (name or "").strip()
        if not name:
            return None
        libraries = self.getLibraries()
        library = {
            "id": str(uuid.uuid4()),
            "name": name,
            "description": description or "",
            "roots": [],
            "fields": [],
        }
        libraries.append(library)
        self._saveLibraries(libraries)
        return library

    # --------------------------------------------------------
    # Method: renameLibrary
    # --------------------------------------------------------
    def renameLibrary(self, library_id, name):
        name = (name or "").strip()
        if not library_id or not name:
            return None
        library = self._findLibrary(library_id)
        if library is None:
            return None
        library["name"] = name
        self._saveLibraries(self.getLibraries())
        self._rewriteMarkers(library)
        return library

    # --------------------------------------------------------
    # Method: deleteLibrary
    # Purpose: Remove the library and every folder value in it.
    #          Marker files stay, so an imported copy can find
    #          the same roots.
    # --------------------------------------------------------
    def deleteLibrary(self, library_id):
        libraries = self.getLibraries()
        kept = [library for library in libraries if library.get("id") != library_id]
        if len(kept) == len(libraries):
            return False
        tags = {key: r for key, r in self.getFolderTags().items()
                if not isinstance(r, dict) or r.get("library_id") != library_id}
        return self._commit(kept, tags)

    # --------------------------------------------------------
    # Method: addRoot
    # Purpose: Attach a folder to an existing library and write
    #          the marker used to find it later.
    # --------------------------------------------------------
    def addRoot(self, library_id, root_path, root_name="", *, local_only=False):
        root_path = displayPath(root_path)
        if not library_id or not root_path or not os.path.isdir(root_path):
            return None
        library = self._findLibrary(library_id)
        if library is None:
            return None

        # Stage confirmation and the root together. Adding from the UI is local by default.
        libraries = copy.deepcopy(self.getLibraries())
        library = next(lib for lib in libraries if lib["id"] == library_id)
        root = next((r for r in library["roots"]
                     if normalizePath(r.get("path")) == normalizePath(root_path)), None)
        if root is None:
            root = {"id": str(uuid.uuid4()), "name": os.path.basename(root_path) or library["name"]}
            library["roots"].append(root)
        if (root_name or "").strip():
            root["name"] = root_name.strip()
        root.update(path=root_path, last_seen_path=root_path, is_available=True)
        if not local_only:
            root["marker_warning"] = not self._writeMarker(root_path, library, root)
        state = checkRoot(root_path, library_id, root["id"]).state
        root["marker_state"] = state
        confirm = (library_id, root["id"]) if local_only and state == "unverified" else None
        if not self._commit(libraries, self.getFolderTags(), confirm=confirm):
            return None
        return {"library": library, "root": root}

    # --------------------------------------------------------
    # Method: registerLibraryRoot
    # Purpose: Create the named library when it is missing, then
    #          add the root. Kept for callers that still pass a name.
    # --------------------------------------------------------
    def registerLibraryRoot(self, library_name, root_path, root_name="", description=""):
        library_name = (library_name or "").strip()
        root_path = displayPath(root_path)
        if not library_name or not root_path or not os.path.isdir(root_path):
            return None

        folded = foldText(library_name)
        library = None
        for candidate in self.getLibraries():
            if foldText(candidate.get("name", "")) == folded:
                library = candidate
                break
        if library is None:
            library = self.createLibrary(library_name, description=description)
        elif description and not library.get("description"):
            library["description"] = description
            self._saveLibraries(self.getLibraries())
        if library is None:
            return None
        library.setdefault("fields", [])
        return self.addRoot(library.get("id", ""), root_path, root_name=root_name)

    # --------------------------------------------------------
    # Method: renameRoot
    # --------------------------------------------------------
    def renameRoot(self, library_id, root_id, name):
        name = (name or "").strip()
        if not name:
            return None
        library = self._findLibrary(library_id)
        root = self._findRoot(library, root_id)
        if root is None:
            return None
        root["name"] = name
        self._saveLibraries(self.getLibraries())
        if self.connection(library_id, root, live=True) == "connected":
            self._writeMarker(root["path"], library, root)
        return root

    # --------------------------------------------------------
    # Method: removeRoot
    # Purpose: Drop the root and its folder values. The folder
    #          on disk is left alone, including its marker.
    # --------------------------------------------------------
    def removeRoot(self, library_id, root_id):
        libraries = copy.deepcopy(self.getLibraries())
        library = next((lib for lib in libraries if lib["id"] == library_id), None)
        if library is None:
            return False
        roots = library.get("roots", [])
        kept = [root for root in roots if root.get("id") != root_id]
        if len(kept) == len(roots):
            return False
        library["roots"] = kept
        tags = {key: r for key, r in self.getFolderTags().items()
                if not isinstance(r, dict) or (r.get("library_id"), r.get("root_id")) != (library_id, root_id)}
        return self._commit(libraries, tags)

    def connection(self, library_id, root, *, live=False):
        path = root.get("path", "")
        state = (checkRoot(path, library_id, root["id"]).state if live else
                 root.get("marker_state", "checking" if root.get("is_available") else "offline"))
        if state == "unverified" and path:
            if self._localRoots().get(library_id, {}).get(root["id"]) == normalizePath(path):
                return "local"
        return state

    def displayLibraries(self):
        libraries = copy.deepcopy(self.getLibraries())
        for library in libraries:
            for root in library.get("roots", []):
                root["connection"] = self.connection(library["id"], root)
        return libraries

    def confirmRoot(self, library_id, root_id, path, *, shared=False):
        """Remember exactly this path. Only an explicit shared request creates a marker."""
        path = displayPath(path)
        libraries = copy.deepcopy(self.getLibraries())
        library = next((lib for lib in libraries if lib["id"] == library_id), None)
        root = self._findRoot(library, root_id)
        check = checkRoot(path, library_id, root_id)
        if not root or check.state in ("offline", "conflict"):
            return False
        if any(r["id"] != root_id and normalizePath(r.get("path")) == normalizePath(path)
               for r in library["roots"]):
            return False
        if shared and check.state != "connected":
            if not self._writeMarker(path, library, root, create_only=True):
                return False
            check = checkRoot(path, library_id, root_id)
            if check.state != "connected":
                return False
        root.update(path=path, last_seen_path=path, is_available=True, marker_state=check.state)
        root.pop("marker_warning", None)
        tags = copy.deepcopy(self.getFolderTags())
        for record in tags.values():
            if (record.get("library_id"), record.get("root_id")) == (library_id, root_id):
                record["resolved_path"] = joinRoot(path, record.get("relative_path", ""))
        return self._commit(libraries, tags, confirm=(library_id, root_id) if not shared else None)

    # --------------------------------------------------------
    # Method: locateRoot
    # Purpose: Point an offline root at a folder on this computer
    #          and rewrite its marker there.
    # --------------------------------------------------------
    def locateRoot(self, library_id, root_id, new_path):
        new_path = displayPath(new_path)
        if not new_path or not os.path.isdir(new_path):
            return None
        library = self._findLibrary(library_id)
        root = self._findRoot(library, root_id)
        if root is None:
            return None
        for other in library.get("roots", []):
            if other.get("id") != root_id and normalizePath(other.get("path", "")) == normalizePath(new_path):
                return None

        old_path = normalizePath(root.get("path", ""))
        if not self._writeMarker(new_path, library, root):
            return None
        root.pop("marker_warning", None)
        if old_path and old_path != normalizePath(new_path):
            self._removeMarkerIfMatch(old_path, library_id, root_id)
        root["path"] = new_path
        root["last_seen_path"] = new_path
        root["is_available"] = True
        root["marker_state"] = "connected"
        self._saveLibraries(self.getLibraries())
        self._refreshResolvedFolderPaths()
        return root

    # --------------------------------------------------------
    # Method: getFields
    # --------------------------------------------------------
    def getFields(self, library_id):
        library = self._findLibrary(library_id)
        if library is None:
            return []
        return [dict(field) for field in library.get("fields", []) if field.get("id")]

    # --------------------------------------------------------
    # Method: createField
    # Purpose: Add a field, or return the one that already has
    #          this name under Turkish-aware comparison.
    # --------------------------------------------------------
    def createField(self, library_id, name):
        name = (name or "").strip()
        if not library_id or not name:
            return None
        library = self._findLibrary(library_id)
        if library is None:
            return None
        field = self._ensureField(library, name)
        self._saveLibraries(self.getLibraries())
        return dict(field)

    # --------------------------------------------------------
    # Method: renameField
    # Purpose: Rename a field. Returns None when another field
    #          in the library already uses that name.
    # --------------------------------------------------------
    def renameField(self, library_id, field_id, name):
        name = (name or "").strip()
        if not name:
            return None
        library = self._findLibrary(library_id)
        if library is None:
            return None
        folded = foldText(name)
        target = None
        for field in library.get("fields", []):
            if field.get("id") == field_id:
                target = field
                continue
            if foldText(field.get("name", "")) == folded:
                return None
        if target is None:
            return None
        target["name"] = name
        self._saveLibraries(self.getLibraries())
        return dict(target)

    # --------------------------------------------------------
    # Method: deleteField
    # Purpose: Remove the field from the library and from every
    #          folder that used it.
    # --------------------------------------------------------
    def deleteField(self, library_id, field_id):
        libraries = copy.deepcopy(self.getLibraries())
        library = next((lib for lib in libraries if lib["id"] == library_id), None)
        if library is None or not field_id:
            return False
        fields = library.get("fields", [])
        kept = [field for field in fields if field.get("id") != field_id]
        if len(kept) == len(fields):
            return False
        library["fields"] = kept
        folder_tags = copy.deepcopy(self.getFolderTags())
        for key, record in list(folder_tags.items()):
            if not isinstance(record, dict) or record.get("library_id") != library_id:
                continue
            values = record.get("fields") or {}
            if field_id in values:
                values.pop(field_id, None)
                record["fields"] = values
            if not self._recordHasValues(record):
                folder_tags.pop(key, None)
        return self._commit(libraries, folder_tags)

    # --------------------------------------------------------
    # Method: getFieldValues
    # Purpose: Distinct values already used for one field, in
    #          their stored spelling.
    # --------------------------------------------------------
    def getFieldValues(self, library_id, field_id):
        return self.valueIndex(library_id)[0].get(field_id, [])

    def applyFieldEdits(self, library_id, targets, before, edits):
        """Revalidate the original identities and commit the entire edit together."""
        libraries = copy.deepcopy(self.getLibraries())
        library = next((lib for lib in libraries if lib["id"] == library_id), None)
        if not library or not targets:
            return False
        tags = dict(self.getFolderTags())
        mapping = {c["temp_id"]: self._ensureField(library, c["name"])["id"]
                   for c in edits["created"] if c["temp_id"] in edits["fields"]}
        known = {f["id"]: {valueKey(v): v for v in f.get("values", [])}
                 for f in library["fields"]}
        after = {}
        for fid, values in edits["fields"].items():
            fid = mapping.get(fid, fid)
            if fid not in known:
                return False
            after[fid] = [known[fid].setdefault(valueKey(v), v) for v in _cleanValues(values)]
        for field in library["fields"]:
            field["values"] = list(known[field["id"]].values())
        checked = set()
        for path, key in targets:
            context = self.resolveFolderContext(path, library_id)
            if not context or context["folder_key"] != key:
                return False
            root = context["root"]
            if root["id"] not in checked:
                if self.connection(library_id, root, live=True) not in ("connected", "local"):
                    return False
                checked.add(root["id"])
            record = dict(tags.get(key, {}))
            # Resolve new input against this folder too, preserving local historical spellings.
            existing = record.get("fields", {})
            local = {}
            for fid, values in after.items():
                spelling = {valueKey(v): v for v in existing.get(fid, [])}
                local[fid] = [spelling.get(valueKey(v), v) for v in values]
            merged = mergeFieldEdits(existing, before, local)
            if merged or record.get("note"):
                record.update(library_id=library_id, root_id=context["root"]["id"],
                              relative_path=context["relative_path"], resolved_path=path,
                              fields=merged)
                tags[key] = record
            else:
                tags.pop(key, None)
        return self._commit(libraries, tags)

    # --------------------------------------------------------
    # Method: setFolderFields
    # Purpose: Save field values for a folder inside the given
    #          library. An empty set removes the folder record.
    # --------------------------------------------------------
    def setFolderFields(self, folder_path, library_id, fields, note=None):
        context = self.resolveFolderContext(folder_path, library_id)
        if context is None or self.connection(library_id, context["root"], live=True) not in ("connected", "local"):
            return None

        allowed = {field.get("id") for field in context["library"].get("fields", [])}
        cleaned = {}
        for field_id, values in (fields or {}).items():
            if field_id not in allowed:
                continue
            kept = _cleanValues(values)
            if kept:
                cleaned[field_id] = kept

        key = context["folder_key"]
        folder_tags = self.getFolderTags()
        existing = folder_tags.get(key) if isinstance(folder_tags.get(key), dict) else {}
        kept_note = existing.get("note", "") if note is None else (note or "").strip()
        if not cleaned and not kept_note:
            if key in folder_tags:
                folder_tags.pop(key, None)
                self._saveFolderTags(folder_tags)
            return None

        folder_tags[key] = {
            "library_id": context["library"]["id"],
            "root_id": context["root"]["id"],
            "relative_path": storeRelativePath(context["relative_path"]),
            "resolved_path": displayPath(folder_path),
            "fields": cleaned,
            "note": kept_note,
        }
        self._seedValues(context["library"], [folder_tags[key]])
        self._saveFolderTags(folder_tags)
        return folder_tags[key]

    # --------------------------------------------------------
    # Method: getFolderRecordForPath
    # --------------------------------------------------------
    def getFolderRecordForPath(self, folder_path, library_id=""):
        context = self.resolveFolderContext(folder_path, library_id)
        if context is None:
            return None
        record = self.getFolderTags().get(context["folder_key"])
        if not isinstance(record, dict):
            return None
        return record

    # --------------------------------------------------------
    # Method: resolveFolderContext
    # Purpose: Find the library root that contains this folder.
    #          When a library id is given, only that library matches.
    # --------------------------------------------------------
    def resolveFolderContext(self, folder_path, library_id=""):
        folder_path = displayPath(folder_path)
        if not folder_path or not os.path.isdir(folder_path):
            return None

        matches = []
        for library in self.getLibraries():
            if library_id and library.get("id") != library_id:
                continue
            for root in library.get("roots", []):
                root_path = displayPath(root.get("path", ""))
                if not root_path or not isPathInsideRoot(folder_path, root_path):
                    continue
                if not os.path.isdir(root_path):
                    continue
                rel_path = storeRelativePath(os.path.relpath(folder_path, root_path))
                matches.append({
                    "library": library,
                    "root": root,
                    "relative_path": rel_path,
                    "folder_key": buildFolderKey(library.get("id", ""), root.get("id", ""), rel_path),
                    "matched_root_length": len(root_path),
                })

        if not matches:
            return None
        return max(matches, key=lambda item: item["matched_root_length"])

    # --------------------------------------------------------
    # Method: findFolders
    # Purpose: Folders in one library that match the field filters.
    #          No filters returns every folder that has values.
    # --------------------------------------------------------
    def findFolders(self, library_id="", filters=None, *, folder_availability=None):
        active = {}
        for field_id, terms in (filters or {}).items():
            usable = [term for term in (terms or []) if str(term).strip()]
            if usable:
                active[field_id] = usable

        libraries_by_id = {library.get("id", ""): library for library in self.getLibraries()}
        roots_by_key = {}
        for library in self.getLibraries():
            for root in library.get("roots", []):
                roots_by_key[(library.get("id", ""), root.get("id", ""))] = root

        results = []
        for record in self.getFolderTags().values():
            if not isinstance(record, dict):
                continue
            if library_id and record.get("library_id") != library_id:
                continue
            field_map = record.get("fields") or {}
            if not isinstance(field_map, dict):
                field_map = {}
            if not matchesFolderFilters(field_map, active):
                continue

            library = libraries_by_id.get(record.get("library_id", ""))
            root = roots_by_key.get((record.get("library_id", ""), record.get("root_id", "")))
            if not library or not root:
                continue

            rel_path = storeRelativePath(record.get("relative_path", ""))
            root_path = displayPath(root.get("path", ""))
            resolved_path = joinRoot(root_path, rel_path)
            available = bool(root.get("is_available") and resolved_path)
            if available:
                path = resolved_path
                available = (
                    os.path.isdir(path) if folder_availability is None else folder_availability.get(path, True)
                )
            display_name = os.path.basename(resolved_path or rel_path) or library.get("name", "Folder")

            field_defs = {field.get("id"): field for field in library.get("fields", [])}
            field_rows = []
            for field_id, values in field_map.items():
                field = field_defs.get(field_id)
                if not field:
                    continue
                field_rows.append({
                    "id": field_id,
                    "name": field.get("name", ""),
                    "values": list(values),
                })
            field_rows.sort(key=lambda row: foldText(row["name"]))

            results.append({
                "display_name": display_name,
                "library_id": library.get("id", ""),
                "library_name": library.get("name", ""),
                "root_id": root.get("id", ""),
                "root_name": root.get("name", ""),
                "relative_path": rel_path,
                "resolved_path": resolved_path,
                "is_available": available,
                "connection": self.connection(library["id"], root),
                "fields": field_rows,
                "field_map": {field_id: list(values) for field_id, values in field_map.items()},
                "note": record.get("note", ""),
            })

        results.sort(key=lambda item: (
            foldText(item["root_name"]),
            foldText(item["display_name"]),
            foldText(item["relative_path"]),
        ))
        return results

    # --------------------------------------------------------
    # Method: findFirstAvailableRootPath
    # --------------------------------------------------------
    def findFirstAvailableRootPath(self, library_id):
        for library in self.getLibraries():
            if library.get("id") != library_id:
                continue
            for root in library.get("roots", []):
                root_path = displayPath(root.get("path", ""))
                if root_path and os.path.isdir(root_path):
                    return root_path
        return ""

    # --------------------------------------------------------
    # Method: exportLibrary
    # Purpose: Write one library file. Roots keep a hint path,
    #          and folder places are stored relative to the root.
    # --------------------------------------------------------
    def exportLibrary(self, library_id, path):
        library = self._findLibrary(library_id)
        if library is None or not path:
            return False
        folders = []
        for record in self.getFolderTags().values():
            if not isinstance(record, dict) or record.get("library_id") != library_id:
                continue
            folders.append({
                "root_id": record.get("root_id", ""),
                "relative_path": storeRelativePath(record.get("relative_path", "")),
                "fields": record.get("fields") or {},
                "note": record.get("note", ""),
            })
        payload = {
            "format": LIBRARY_FILE_FORMAT,
            "format_version": LIBRARY_FILE_VERSION,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "app_version": APP_VERSION,
            "library": {
                "id": library.get("id", ""),
                "name": library.get("name", ""),
                "description": library.get("description", ""),
                "fields": [
                    {"id": field.get("id", ""), "name": field.get("name", ""),
                     "values": field.get("values", [])}
                    for field in library.get("fields", [])
                ],
                "roots": [
                    {
                        "id": root.get("id", ""),
                        "name": root.get("name", ""),
                        "hint_path": root.get("last_seen_path") or root.get("path") or "",
                    }
                    for root in library.get("roots", [])
                ],
            },
            "folders": folders,
        }
        try:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=4, ensure_ascii=False)
        except OSError:
            return False
        return True

    # --------------------------------------------------------
    # Method: importLibrary
    # Purpose: Add a library from a file. When the same library
    #          is already stored, replace must be True or the
    #          call reports a conflict and changes nothing.
    #          After a successful import, roots are scanned.
    # --------------------------------------------------------
    def importLibrary(self, path, replace=False, *, refresh=True):
        data = self._readLibraryExport(path)
        if data is None:
            return None
        incoming = data["library"]
        library_id = incoming.get("id") or ""
        name = (incoming.get("name") or "").strip()
        if not library_id or not name:
            return None

        exists = self._findLibrary(library_id) is not None
        if exists and not replace:
            return {
                "conflict": True,
                "library_id": library_id,
                "name": name,
            }

        libraries = [library for library in self.getLibraries() if library.get("id") != library_id]
        folder_tags = dict(self.getFolderTags())
        if exists:
            for key, record in list(folder_tags.items()):
                if isinstance(record, dict) and record.get("library_id") == library_id:
                    folder_tags.pop(key, None)

        roots = []
        for root in incoming.get("roots") or []:
            root_id = root.get("id") or str(uuid.uuid4())
            hint = root.get("hint_path") or ""
            hint_norm = displayPath(hint) if hint else ""
            available = False
            path_now = ""
            if hint_norm and os.path.isdir(hint_norm):
                marker = readLibraryMarker(hint_norm)
                if (
                    marker
                    and marker.get("library_id") == library_id
                    and marker.get("root_id") == root_id
                ):
                    available = True
                    path_now = hint_norm
            roots.append({
                "id": root_id,
                "name": (root.get("name") or "").strip() or "Root",
                "path": path_now,
                "last_seen_path": hint_norm,
                "is_available": available,
            })

        fields = []
        seen_names = set()
        for field in incoming.get("fields") or []:
            field_name = (field.get("name") or "").strip()
            if not field_name:
                continue
            folded = foldText(field_name)
            if folded in seen_names:
                continue
            seen_names.add(folded)
            fields.append({
                "id": field.get("id") or str(uuid.uuid4()),
                "name": field_name,
                "values": field.get("values", []) if isinstance(field.get("values"), list) else [],
            })

        library = {
            "id": library_id,
            "name": name,
            "description": incoming.get("description") or "",
            "fields": fields,
            "roots": roots,
        }
        libraries.append(library)

        allowed = {field["id"] for field in fields}
        root_ids = {root["id"] for root in roots}
        roots_by_id = {root["id"]: root for root in roots}
        for folder in data.get("folders") or []:
            if not isinstance(folder, dict):
                continue
            root_id = folder.get("root_id", "")
            if root_id not in root_ids:
                continue
            cleaned = {}
            for field_id, values in (folder.get("fields") or {}).items():
                if field_id not in allowed:
                    continue
                kept = _cleanValues(values if isinstance(values, list) else [])
                if kept:
                    cleaned[field_id] = kept
            rel = storeRelativePath(folder.get("relative_path", ""))
            note = (folder.get("note") or "").strip()
            if not cleaned and not note:
                continue
            root = roots_by_id[root_id]
            resolved = ""
            if root.get("is_available") and root.get("path"):
                resolved = joinRoot(root["path"], rel)
            folder_tags[buildFolderKey(library_id, root_id, rel)] = {
                "library_id": library_id,
                "root_id": root_id,
                "relative_path": rel,
                "resolved_path": resolved,
                "fields": cleaned,
                "note": note,
            }
        self._seedValues(library, [r for r in folder_tags.values()
                                   if isinstance(r, dict) and r.get("library_id") == library_id])
        if not self._commit(libraries, folder_tags, replacing=library_id):
            return None
        if refresh:
            self.refreshLibraries()
        restored = self._findLibrary(library_id)
        return {
            "conflict": False,
            "library": restored or library,
        }

    # --------------------------------------------------------
    # Method: refreshLibraries
    # Purpose: Reconnect saved roots, update availability, and
    #          repair paths when marker files are rediscovered.
    # --------------------------------------------------------
    def refreshLibraries(self):
        snapshot = copy.deepcopy(self.getLibraries())
        return self.applyLibraryDiscovery(snapshot, self.discoverLibraryRoots(snapshot))

    def applyLibraryDiscovery(self, snapshot, discovered):
        """Apply a scan to roots that still have the paths it checked."""
        scanned_paths = {
            (library.get("id", ""), root.get("id", "")): root.get("path", "")
            for library in snapshot for root in library.get("roots", [])
        }
        libraries = copy.deepcopy(self.getLibraries())
        changed = False

        for library in libraries:
            for root in library.get("roots", []):
                key = (library.get("id", ""), root.get("id", ""))
                if key not in scanned_paths or scanned_paths[key] != root.get("path", ""):
                    continue
                check = discovered.get(key, RootCheck("", "offline"))
                resolved_path = check.path
                updated = {"is_available": bool(resolved_path), "marker_state": check.state}
                if resolved_path:
                    updated.update(path=resolved_path, last_seen_path=resolved_path)
                if any(root.get(name) != value for name, value in updated.items()):
                    root.update(updated)
                    changed = True

        if changed:
            self._settings.setLibraries(libraries)
        if self._updateResolvedFolderPaths() or changed:
            self._settings.saveState()
        return libraries

    # --------------------------------------------------------
    # Internal: find a library or root in the saved list
    # --------------------------------------------------------
    def _findLibrary(self, library_id):
        if not library_id:
            return None
        for library in self.getLibraries():
            if library.get("id") == library_id:
                return library
        return None

    def _findRoot(self, library, root_id):
        if library is None or not root_id:
            return None
        for root in library.get("roots", []):
            if root.get("id") == root_id:
                return root
        return None

    # --------------------------------------------------------
    # Internal: add a field or return the one with the same name
    # --------------------------------------------------------
    def _ensureField(self, library, name):
        name = (name or "").strip()
        folded = foldText(name)
        fields = library.setdefault("fields", [])
        for field in fields:
            if foldText(field.get("name", "")) == folded:
                return field
        field = {"id": str(uuid.uuid4()), "name": name}
        fields.append(field)
        return field

    def _recordHasValues(self, record):
        for values in (record.get("fields") or {}).values():
            if _cleanValues(values if isinstance(values, list) else []):
                return True
        return bool((record.get("note") or "").strip())

    # --------------------------------------------------------
    # Internal: turn "category:value" tags into fields once
    # --------------------------------------------------------
    def _migrateLegacyTags(self):
        libraries = self.getLibraries()
        folder_tags = self.getFolderTags()
        libraries_by_id = {}
        libraries_changed = False
        for library in libraries:
            if not isinstance(library, dict):
                continue
            libraries_by_id[library.get("id", "")] = library
            if not isinstance(library.get("fields"), list):
                library["fields"] = []
                libraries_changed = True
            if not isinstance(library.get("roots"), list):
                library["roots"] = []
                libraries_changed = True

        migrated = {}
        tags_changed = False
        for key, record in folder_tags.items():
            if not isinstance(record, dict):
                migrated[key] = record
                continue
            rel = storeRelativePath(record.get("relative_path", ""))
            if record.get("relative_path", "") != rel:
                record["relative_path"] = rel
                tags_changed = True

            tags = record.get("tags")
            if isinstance(tags, list):
                library = libraries_by_id.get(record.get("library_id", ""))
                field_map = record.get("fields") if isinstance(record.get("fields"), dict) else {}
                if library is not None:
                    for tag in tags:
                        text = (tag or "").strip()
                        if not text:
                            continue
                        if ":" in text:
                            field_name, _, value = text.partition(":")
                            field_name = field_name.strip() or "Tag"
                            value = value.strip()
                        else:
                            field_name, value = "Tag", text
                        if not value:
                            continue
                        field = self._ensureField(library, field_name)
                        libraries_changed = True
                        values = field_map.setdefault(field["id"], [])
                        if foldText(value) not in {foldText(item) for item in values}:
                            values.append(value)
                    record["fields"] = field_map
                    record.pop("tags", None)
                    tags_changed = True
            elif not isinstance(record.get("fields"), dict):
                record["fields"] = {}
                tags_changed = True

            new_key = buildFolderKey(
                record.get("library_id", ""),
                record.get("root_id", ""),
                record.get("relative_path", ""),
            )
            if new_key != key:
                tags_changed = True
            migrated[new_key] = record

        if libraries_changed:
            self._saveLibraries(libraries)
        if tags_changed or migrated.keys() != folder_tags.keys():
            self._saveFolderTags(migrated)

    # --------------------------------------------------------
    # Internal: write marker file to a root
    # --------------------------------------------------------
    def _writeMarker(self, root_path, library, root, *, create_only=False):
        marker_path = os.path.join(root_path, LIBRARY_MARKER_FILENAME)
        if os.path.lexists(marker_path):
            existing = readLibraryMarker(root_path) or {}
            if (existing.get("library_id"), existing.get("root_id")) != (library["id"], root["id"]):
                return False
        data = {
            "version": LIBRARY_MARKER_VERSION,
            "library_id": library.get("id", ""),
            "library_name": library.get("name", ""),
            "root_id": root.get("id", ""),
            "root_name": root.get("name", ""),
        }
        try:
            with open(marker_path, "x" if create_only else "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=4, ensure_ascii=False)
            setHiddenFile(marker_path)
        except OSError:
            return False
        return True

    def _rewriteMarkers(self, library):
        for root in library.get("roots", []):
            root_path = root.get("path", "")
            if self.connection(library["id"], root, live=True) == "connected":
                self._writeMarker(root_path, library, root)

    def _removeMarkerIfMatch(self, root_path, library_id, root_id):
        if not root_path or not os.path.isdir(root_path):
            return
        marker = readLibraryMarker(root_path)
        if not marker:
            return
        if marker.get("library_id") != library_id or marker.get("root_id") != root_id:
            return
        try:
            os.remove(os.path.join(root_path, LIBRARY_MARKER_FILENAME))
        except OSError:
            pass

    # --------------------------------------------------------
    # Internal: reconcile folder paths after a root moves
    # --------------------------------------------------------
    def _refreshResolvedFolderPaths(self):
        if self._updateResolvedFolderPaths():
            self._settings.saveState()

    def _updateResolvedFolderPaths(self):
        folder_tags = copy.deepcopy(self.getFolderTags())
        changed = False
        roots_by_key = {}
        for library in self.getLibraries():
            for root in library.get("roots", []):
                roots_by_key[(library.get("id", ""), root.get("id", ""))] = root

        for record in folder_tags.values():
            if not isinstance(record, dict):
                continue
            root = roots_by_key.get((record.get("library_id", ""), record.get("root_id", "")))
            if root is None:
                continue
            relative = storeRelativePath(record.get("relative_path", ""))
            if root.get("is_available") and root.get("path"):
                resolved = joinRoot(root["path"], relative)
            else:
                resolved = ""
            if record.get("relative_path") != relative or record.get("resolved_path") != resolved:
                record.update(relative_path=relative, resolved_path=resolved)
                changed = True

        if changed:
            self._settings.setFolderTags(folder_tags)
        return changed

    # --------------------------------------------------------
    # Internal: discover roots by saved path and marker scans
    # --------------------------------------------------------
    def discoverLibraryRoots(self, libraries, cancel_check=None):
        discovered = {}
        missing_keys = set()

        for library in libraries:
            for root in library.get("roots", []):
                if cancel_check and cancel_check():
                    return {}
                key = (library.get("id", ""), root.get("id", ""))
                root_path = displayPath(root.get("path", ""))
                check = checkRoot(root_path, *key)
                if check.path:
                    discovered[key] = check
                else:
                    missing_keys.add(key)

        if not missing_keys:
            return discovered

        for base_path in self._candidateScanBases():
            if cancel_check and cancel_check():
                return {}
            for candidate_path, marker in findMarkerDirectories(base_path, cancel_check=cancel_check):
                key = (marker.get("library_id", ""), marker.get("root_id", ""))
                if key in missing_keys:
                    discovered[key] = RootCheck(displayPath(candidate_path), "connected")
                    missing_keys.remove(key)
                if not missing_keys:
                    return discovered

        return discovered

    # --------------------------------------------------------
    # Internal: folders worth scanning for a moved root
    # --------------------------------------------------------
    def _candidateScanBases(self):
        bases = []
        home = os.path.expanduser("~")
        if os.path.isdir(home):
            bases.append(home)
        if os.name == "nt":
            for letter in string.ascii_uppercase:
                drive = f"{letter}:\\"
                if os.path.isdir(drive):
                    bases.append(drive)
        else:
            for candidate in ("/Volumes", "/media", "/mnt", "/"):
                if os.path.isdir(candidate):
                    bases.append(candidate)
        return bases

    # --------------------------------------------------------
    # Internal: read and check a library export file
    # --------------------------------------------------------
    def _readLibraryExport(self, path):
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("format") != LIBRARY_FILE_FORMAT:
            return None
        if data.get("format_version") != LIBRARY_FILE_VERSION:
            return None
        library = data.get("library")
        folders = data.get("folders")
        if not isinstance(library, dict) or not isinstance(folders, list):
            return None
        return data
