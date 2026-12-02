"""把 JUnit 报告中的失败用例输出为 GitHub Actions annotation（CI 失败时调用）。"""

import sys
import xml.etree.ElementTree as ET

path = sys.argv[1] if len(sys.argv) > 1 else "pytest-report.xml"
for case in ET.parse(path).iter("testcase"):
    for tag in ("failure", "error"):
        node = case.find(tag)
        if node is None:
            continue
        message = " ".join((node.get("message") or node.text or "").split())[:400]
        print(f"::error title={case.get('classname')}.{case.get('name')}::{message}")
