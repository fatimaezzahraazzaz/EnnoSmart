"""Add V66 to a copy of the OVH frontend without replacing its existing pages."""
import re
import sys
from pathlib import Path


def insert(text, pattern, replacement, expected=1):
    updated, count = re.subn(pattern, replacement, text, flags=re.MULTILINE)
    if count != expected:
        raise ValueError(f"Expected {expected} frontend anchors, found {count}: {pattern}")
    return updated


def prepare(frontend):
    shell_path = frontend / "components/ennosmart/app-shell.tsx"
    api_path = frontend / "lib/api.ts"
    shell = shell_path.read_text(encoding="utf-8")
    api = api_path.read_text(encoding="utf-8")
    shell = insert(shell, r"^const EnnoScholarV4Chat =",
        'const EnnoScholarV66Chat = dynamic(() => import("@/components/ennosmart/ennoscholar-v66-chat"), { ssr: false })\n\n\\g<0>')
    shell = insert(shell, r'^  \| "scholar-v4"$', '\\g<0>\n  | "scholar-v66"')
    shell = insert(shell, r'^  \{\n    id: "scholar-v4" as AppPage,\n[^}]*?^  \},',
        '  { id: "scholar-v66" as AppPage, label: "EnnoScholar", icon: BookOpen },')
    shell = re.sub(r'(^    id: "scholar" as AppPage,\n    label: ")EnnoScholar(",)', r'\1EnnoScholar historique\2', shell, flags=re.MULTILINE)
    shell = insert(shell, r'^    "scholar-v4": [^\n]+$', '\\g<0>\n    "scholar-v66": "Assistant scientifique et rédaction CIR",')
    shell = insert(shell, r'^([ \t]+)"scholar-v4",$', '\\1"scholar-v66",', expected=3)
    shell = insert(shell, r'item.id === "scholar-v4" && <span([^\n]*>Nouveau</span>)', r'item.id === "scholar-v66" && <span\1')
    shell = insert(shell, r'^    activePage === "scholar-v4" \|\|$', '\\g<0>\n    activePage === "scholar-v66" ||')
    shell = insert(shell, r'<div className="flex h-screen overflow-hidden bg-background">',
        '<div className={cn("flex overflow-hidden bg-background", activePage === "scholar-v66" ? "h-dvh" : "h-screen")}>')
    shell = insert(shell, r'^      case "scholar-v4":$',
        '      case "scholar-v66":\n        return <EnnoScholarV66Chat userId={user.id} showBudget={user.role === "superadmin"} />\n\\g<0>')
    api = insert(api, r'^async function apiRequest<T>\(', r"export \g<0>")
    api = insert(api, r'^  requireAuth = true\n\): Promise<T> \{',
        '  requireAuth = true,\n  responseFormat: "json" | "blob" = "json"\n): Promise<T> {')
    api = insert(api, r'^  let data: any = null$',
        '  if (response.ok && responseFormat === "blob") return await response.blob() as T\n\n\\g<0>')
    shell_path.write_text(shell, encoding="utf-8")
    api_path.write_text(api, encoding="utf-8")


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
