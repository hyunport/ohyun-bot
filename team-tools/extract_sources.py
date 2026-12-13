# /// script
# requires-python = ">=3.12"
# dependencies = ["beautifulsoup4>=4.12,<5", "markdownify>=1.2,<2", "pypdf>=5,<7"]
# ///
"""원본을 보존하고 kordoc 원시 추출본과 HTML 대조용 Markdown을 생성한다."""
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from bs4 import BeautifulSoup
from markdownify import markdownify
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
PROJECT = json.loads((ROOT / "projects.json").read_text())["aio-final-project"]
SOURCE_ROOT = Path(PROJECT["source_root"])
VERSION = "4.24.59"


def main():
    raw = ROOT / "extracted" / "kordoc"
    raw.mkdir(parents=True, exist_ok=True)
    doc_dir = SOURCE_ROOT / "Doc"
    sources = sorted(doc_dir.rglob("*.pdf")) + sorted(doc_dir.rglob("*.docx"))
    if not sources:
        raise ValueError(f"원본 문서가 없습니다: {doc_dir}")
    if len({s.stem for s in sources}) != len(sources):
        raise ValueError("하위 폴더에 파일 이름(stem)이 겹치는 문서가 있습니다.")
    subprocess.run(["npx", "-y", f"kordoc@{VERSION}", *map(str, sources),
                    "--table-format", "gfm", "--jobs", "2", "-d", str(raw)], check=True)
    manifest = {"kordoc_version": VERSION, "source_root": str(SOURCE_ROOT), "generated_at": datetime.now(timezone.utc).isoformat(),
                "documents": []}
    for source in sources:
        target = ROOT / "extracted" / f"{source.stem}.md"
        html = source.with_suffix(".html")
        entry = {"source": source.relative_to(SOURCE_ROOT).as_posix(),
                 "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                 "raw_kordoc": (raw / target.name).relative_to(ROOT).as_posix(),
                 "canonical": target.relative_to(ROOT).as_posix()}
        if html.exists():
            soup = BeautifulSoup(html.read_text(), "html.parser")
            sections = soup.select("section")
            pages = len(PdfReader(source).pages)
            if len(sections) != pages:
                raise ValueError(f"HTML 슬라이드 {len(sections)} / PDF 페이지 {pages}: {source.name}")
            text = (f"# {soup.title.get_text(strip=True)}\n\n"
                    f"> 원본: [PDF]({source}) · [HTML]({html})\n"
                    "> HTML의 본문과 표를 읽는 순서대로 변환한 대조본입니다. PDF의 kordoc 원시 추출본은 kordoc/에 보관합니다.\n\n")
            for i, section in enumerate(sections, 1):
                text += f'<a id="slide-{i:02d}"></a>\n\n## 슬라이드 {i:02d}\n\n'
                text += markdownify(str(section), heading_style="ATX", strip=["a"]).strip() + "\n\n"
            entry.update({"html": html.relative_to(SOURCE_ROOT).as_posix(),
                          "html_sha256": hashlib.sha256(html.read_bytes()).hexdigest(),
                          "pdf_pages": pages, "html_slides": len(sections), "method": "HTML semantic extraction"})
        else:
            text = (f"# {source.stem}\n\n> 원본: [DOCX]({source})\n"
                    "> 교육용 가상 샘플입니다. 일정·서비스명·기능·완료 상태는 우리 팀의 확정 내용이 아닙니다.\n\n"
                    + (raw / target.name).read_text() + "\n")
            entry["method"] = f"kordoc {VERSION}"
        target.write_text(text)
        entry["canonical_sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        manifest["documents"].append(entry)
        print(f"대조본: {target.name}")
    (ROOT / "SOURCE-MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
