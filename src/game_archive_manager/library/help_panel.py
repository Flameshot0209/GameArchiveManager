"""Searchable offline workflow help, tied to actual live workspace controls."""
from dataclasses import dataclass
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QLineEdit,QComboBox,QPlainTextEdit


@dataclass(frozen=True)
class Guide:
    key:str
    title:str
    content:str
    contexts:tuple=()


GUIDES=(
Guide("library","Library and navigation", """Use the Library hamburger menu beside the search field to open tools in tabs. In Standard, Create Portable GAM makes a fresh or cloned Portable folder with a matching authenticated Standard setup. In either edition, Retrieve Library from Other Edition safely combines missing library entries and cover history after closing GAM, including independently created libraries. Conflicting identities or evidence stop retrieval without overwriting either library. Close GAM normally to complete creation; existing data and game files are never overwritten. Search titles or consoles (abbreviations and full names are accepted). Filters beside search combine console, archive status, collections and other choices. Expand a game to inspect its versions. List View, Game Details and Add Game are on the same control row. Game Details shows the selected game or version and its preservation evidence.

Switching tabs does not stop active acquisition or background work. Closing an active operation requests a safe stop where supported; wait for it to finish before closing GAM or unplugging storage. F1 opens help for the current workspace.

Standard stores application data separately from the game collection. Portable keeps application-owned data alongside the app; copy the whole portable folder, not only the launcher.""",("library","game details","preservation details")),
Guide("import","Import and export", """Library > Import Spreadsheet... accepts CSV or Excel. Review column mappings, matching options, title suggestions and flagged rows. Confirm only intended new games, existing versions or separate entries; use Review Later for uncertainty. Import Approved Games... writes the reviewed records to the live library.

An imported archived status is not proof that a game file exists. Use Find Existing Archives... to verify actual files. Game acquisition uses eligible pending versions and authorized catalog records.

Library > Export Library... saves a spreadsheet copy; it is not a backup of the physical files. Keep database backups separately from game files.""",("spreadsheet","import","export")),
Guide("titles","Title editor and collections", """Library > Edit Titles... opens the application-owned Title Editor. Find a game or alias, review the exact affected game or version and confirm the edit. Keep previous titles as aliases when appropriate. Review Edit History... shows saved changes. Validated backups are retained; unsafe merges, stale state and conflicting identities are refused.

Add Game... creates a game without a spreadsheet. Right-click a game or console version in the Library or Title Editor to add versions, select a preferred console, manage personal collections or review removal. Removal preserves files and rejects records with protected dependencies.\n\nView Collections... shows source packages and personal collections. Personal memberships can be changed from a game's right-click menu; source package evidence is read-only. A personal collection does not imply a shared physical archive.""",("title editor","title review","collections","package")),
Guide("acquisition","Downloading, extracting and artwork queues", """Library > Acquisition opens the live queue. Advanced > Sources & Destination... lets you choose an authorized catalog, extraction folder and separate download staging folder. Save and restart GAM when requested. Use only sources and files you have permission to access; missing or unapproved source mappings cannot start transfers.

Select a console and Start Acquisition. The queue verifies the download and extraction, registers the verified result, removes only its owned ZIP after safe completion, then queues artwork. Extraction + artwork reports the combined stage; unavailable artwork does not mean the game file is missing.

Stop After Current lets active work finish safely. Advanced provides stage-specific Pause after current / Resume, scheduling modes, Storage Capacity..., Source Sizes..., Use Another Drive... for approved alternate storage, Retry selected failed job, and unmatched-source export/correction import. Review specific errors before retrying. Never unplug a drive while operations are active.""",("acquisition","extraction","pending","download")),
Guide("artwork","Cover artwork", """Library > Artwork... opens the persistent front-cover review. Search or filter games by console, select the precise release and choose a local image you are authorized to use. Review the preview before confirming the assignment. Manual artwork is stored in GAM's application-owned cache.

Automatic retrieval runs independently after verified extraction through configured, permitted providers. When a provider is unavailable, ambiguous or permission is missing, a cover remains pending or needs review. You can retry or assign an authorized local image instead. No account or API key is required to use the core library.""",("artwork",)),
Guide("existing","Verify existing archives", """Library > Find Existing Archives... reviews a selected archive folder, console and candidate matches. Choose only the correct logical game and physical version; review independently known expected hashes when available. GAM verifies native identity and file contents before registering.

A matching file or name alone is not proof of completeness; independent digest evidence is distinct from GAM's computed hash. Folder or package mappings need complete matching member evidence. If an external volume returns under another drive letter, reconnect and recheck its recorded identity before using it. Do not adopt a different physical device just because the path matches.""",("existing archive","find existing","association")),
Guide("migration","Move games and inspect storage", """Library > Move Game Collection...: choose existing source and replacement folders, Review, select eligible archives, then Copy & Update Library. Stop acquisition before moving. GAM copies and verifies before changing the live library location, including reviewed directory and split-package outputs. Originals are retained by default.

Inspect Storage shows observed volume identity, filesystem and capacity. Hardware health is limited to available Windows storage-provider status; Unknown is not a proof of health or an error to ignore. No formatting or repair is performed.

To retry a stopped copy, explicitly enable matching destination reuse; unexpected files or incorrect hashes are refused.""",("move game","migration","storage")),
Guide("cleanup","Optionally remove migrated originals", """After a new verified migration, Library > Review Retained Originals... lets you choose the exact retained-source receipt. Review Originals verifies that the replacement still matches the live library, then checks all original files. Keep a second copy if you want a backup.

Remove Reviewed Originals is separate permanent deletion and requires explicit approval. GAM deletes only exact reviewed files, never unrecognized files or source directories. A changed registration, missing replacement, changed identity or mismatched hash stops removal. Completed removals are recorded individually. Missing files are reported as already absent, not as removed by GAM. Earlier migrations with no exact receipt are intentionally ineligible.""",("retained originals",)),
Guide("legacy","Legacy partial downloads", """Library > Review Legacy Partial Downloads... is for explicitly identified, abandoned partial files. Review the previous source provenance and expected complete replacement evidence. Do not infer ownership from filename or extension. Confirm the exact file and replacement only if you intend permanent removal.

If a file is registered, changed or not supported by the permitted replacement catalog, GAM refuses cleanup. Interrupted file removal and replacement intent preserve evidence; inspect the recorded state before retrying.""",("legacy partial",)),
Guide("tools","Discover and retain tools", """Library > Discover Existing Tools... scans only selected authorized local folders for supported tool candidates. Review the exact executable or artifact and digest before making a managed copy. Discovery does not execute tools, and no system-wide search or unapproved firmware/BIOS download is required.

A managed copy is not a guarantee that an executable is trustworthy or compatible. Only use tools you are authorized to use and trust.""",("discover existing tools","tool discovery")),
Guide("conversion","Convert a verified archive", """Library > Convert Verified Archive... accepts an explicitly approved local JSON profile for a compatible managed converter. Supported input profiles are 3DS (.3ds or .cci) and GBA (.gba) to .cia. Select a verified single-file game and separate output folder. An independently known expected output SHA-256 is optional; without it the result is a derived file, not independently verified.

Review exact converter digest, arguments, source and new CIA filename; Convert requires separate confirmation. The converter runs as trusted local code, not a sandbox. Original archive and library registration remain unchanged. Cancellation terminates the process job; work evidence is retained. Do not assume device installation compatibility without independent qualification.

Profile fields (JSON example with deliberately invalid placeholder values; replace with the exact authorized tool and documented compatible flags):
{
  "format": 1,
  "name": "Reviewed local converter",
  "platform": "3DS",
  "input_extension": ".3ds",
  "output_extension": ".cia",
  "tool_sha256": "REPLACE_WITH_REAL_64_LOWERCASE_HEX_DIGEST",
  "arguments": ["{input}", "{output}"],
  "provenance": "Exact trusted tool version and documentation",
  "max_output_bytes": 1073741824,
  "timeout_seconds": 600
}
Arguments are fixed literal flags and exactly one of each input/output placeholder. The example is schema guidance, not a real converter command; obtain actual documented flags and limits from the authorized tool.""",("convert verified","conversion")),
Guide("media","Prepare console media", """Library > Prepare Console Media... accepts a local approved JSON profile covering an exact console/model and local authorized artifacts. Select the source folder and existing media or staging folder. Confirm copying authority; Review checks filesystem, available space, exact paths and SHA-256. Verify the selected physical device before Prepare Media.

No formatting, flashing, firmware execution, overwriting or console-side installation is performed. Matching completed files can be reused after review; conflicting files stop the operation. Follow the model-specific authorized instructions separately. A staged/verified file is not proof of console compatibility.

Profile schema example (replace all placeholders and values with independently verified, authorized profile evidence):
{
  "format": 1,
  "console": "Exact console family",
  "model": "Exact device model",
  "provenance": "Authorized artifact and documented media requirements",
  "filesystems": ["FAT32"],
  "artifacts": [
    {"source": "local/file.bin", "target": "device-folder/file.bin",
     "size": 1234, "sha256": "REPLACE_WITH_REAL_64_LOWERCASE_HEX_DIGEST"}
  ]
}
Use relative paths with forward slashes, exact file sizes and lower-case SHA-256. The filesystem list must match the device's actual approved requirements; the sample is not a recommendation for any particular console.""",("prepare console media",)),
Guide("maintenance","Portable, updates, backup and uninstall", """Close GAM and allow active operations to stop before relocating its portable folder or disconnecting removable storage. Keep all portable application files together. External archive paths are tracked separately; reconnect external volumes and check recorded identities. Slow removable devices may require extra startup time while integrity is checked.

Both editions are designed to check configured trusted release metadata on startup, without making offline startup depend on it. Unsigned, incompatible or unverifiable updates are not applied. Review/defer an offered update; let active operations finish. Keep backups of the application library, artwork and actual game files.

Use Windows Installed Apps or the Start menu to uninstall Standard. Application-only removal retains application data; complete data removal needs a separate confirmation. Actual game storage must remain outside application-owned removal roots. Portable is installation-independent; after closing it, remove only the portable application folder you intend to discard, not your game collection.""",("updates","settings","backup","uninstall","portable")),
)


def context_key(label):
    label=str(label).casefold()
    if label=="help":return None
    for guide in GUIDES:
        if any(word in label for word in guide.contexts):return guide.key
    return "library"


class HelpPanel(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent)
        self.setWindowTitle("Help")
        outer=QVBoxLayout(self)
        row=QHBoxLayout();outer.addLayout(row)
        self.search=QLineEdit();self.search.setPlaceholderText("Search GAM help...")
        self.topics=QComboBox();self.topics.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.topics.setMinimumContentsLength(12)
        row.addWidget(self.search,1);row.addWidget(self.topics,1)
        self.body=QPlainTextEdit();self.body.setReadOnly(True);outer.addWidget(self.body,1)
        self.search.textChanged.connect(self._filter);self.topics.currentIndexChanged.connect(self._show)
        self._filter()

    def _filter(self,*_):
        before=self.topics.currentData();query=self.search.text().casefold().split()
        self.topics.clear()
        for guide in GUIDES:
            hay=(guide.title+" "+guide.content).casefold()
            if all(word in hay for word in query):self.topics.addItem(guide.title,guide.key)
        old=self.topics.findData(before)
        if old>=0:self.topics.setCurrentIndex(old)
        self._show()

    def _show(self,*_):
        guide=next((g for g in GUIDES if g.key==self.topics.currentData()),None)
        self.body.setPlainText(guide.title+"\n\n"+guide.content if guide else "No matching help topic.")

    def select_context(self,label):
        key=context_key(label)
        if key is None:return
        self.search.clear()
        index=self.topics.findData(key)
        if index>=0:self.topics.setCurrentIndex(index)
