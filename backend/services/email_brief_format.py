"""Turn a Daily Brief narrative (LLM markdown) into email-safe HTML.

Split out of email_service.py; email_service re-exports these names.
"""

import html



BRIEF_SECTION_TOKENS = {"market_highlights", "key_signals", "what_to_watch", "risks_opportunities"}


def _convert_inline_markdown_to_html(text: str) -> str:
    """
    Convert inline Markdown formatting to HTML.
    Handles: **bold**, *italic*, `code`
    Returns HTML with proper tags, text is NOT escaped yet.
    """
    import re
    
    # Convert **bold** to <strong>bold</strong>
    # Use non-greedy matching and handle multiple occurrences
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    
    # Convert *italic* to <em>italic</em> (but not if it's part of **)
    # This regex avoids matching * that are part of **
    text = re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<em>\1</em>', text)
    
    # Convert `code` to <code>code</code>
    text = re.sub(r'`(.+?)`', r'<code style="background:#f1f5f9;padding:2px 4px;border-radius:3px;font-family:monospace;font-size:0.9em;">\1</code>', text)
    
    return text


def _convert_markdown_lists_to_html(text: str) -> str:
    """
    Convert Markdown lists to HTML with proper indentation.
    Handles nested lists with proper <ul> and <li> tags.
    """
    import re
    
    lines = text.split('\n')
    result = []
    list_stack = []  # Track nesting levels
    
    for line in lines:
        # Check if line is a list item
        match = re.match(r'^(\s*)[-*]\s+(.+)$', line)
        
        if match:
            indent = len(match.group(1))
            content = match.group(2)
            
            # Determine nesting level (every 2 spaces = 1 level)
            level = indent // 2
            
            # Close lists if we're going back to a lower level
            while len(list_stack) > level + 1:
                result.append('</ul>')
                list_stack.pop()
            
            # Open new list if needed
            if len(list_stack) <= level:
                result.append('<ul style="margin:8px 0;padding-left:20px;list-style-type:disc;">')
                list_stack.append(level)
            
            # Add list item
            result.append(f'<li style="margin:4px 0;line-height:1.6;">{content}</li>')
        else:
            # Close all open lists before non-list content
            while list_stack:
                result.append('</ul>')
                list_stack.pop()
            
            # Add non-list line
            if line.strip():
                result.append(line)
    
    # Close any remaining open lists
    while list_stack:
        result.append('</ul>')
        list_stack.pop()
    
    return '\n'.join(result)


def _format_brief_narrative_for_email(narrative: str) -> str:
    """
    Format the digest narrative into HTML that roughly matches the Dashboard brief tab styling.
    - If the narrative uses structured sections (## headings + special tokens), render one block per section.
    - Otherwise, render a simple paragraph with preserved line breaks.
    - Converts markdown tables to HTML tables.
    - Converts inline markdown (**bold**, *italic*, `code`) to HTML.
    """
    if not narrative:
        return ""

    lines = narrative.splitlines()
    # Remove standalone special-token lines, then escape every line up front.
    # The narrative is LLM output that may echo raw HTML copied from news pages
    # (phishing <a href>, tracking <img>). Escaping before the markdown
    # converters run means the only live tags in the result are the ones our
    # converters write; none of the markdown syntax we parse (#, -, *, |, `)
    # is touched by html.escape, so headings/lists/tables still render.
    filtered = [
        html.escape(ln) for ln in lines if ln.strip() not in BRIEF_SECTION_TOKENS
    ]

    text = "\n".join(filtered).strip()
    if not text:
        return ""

    # Detect markdown-style sections (## Heading)
    has_headings = any(ln.lstrip().startswith("## ") for ln in filtered)
    if not has_headings:
        # Convert markdown lists to HTML first
        text_with_lists = _convert_markdown_lists_to_html(text)
        # Then convert inline markdown
        escaped = _convert_inline_markdown_to_html(text_with_lists)
        
        # Preserve paragraphs and simple line breaks.
        # Split by double newlines but preserve list HTML
        parts = []
        for p in escaped.replace("\r", "").split("\n\n"):
            p = p.strip()
            if p:
                # If it's already HTML (starts with <ul> or <li>), keep as-is
                if p.startswith('<ul') or p.startswith('<li') or '</ul>' in p:
                    parts.append(p)
                else:
                    parts.append(f"<p style=\"margin:0 0 8px;font-size:14px;line-height:1.7;color:#0f172a;\">{p}</p>")
        return "".join(parts)

    sections = []
    current_title = None
    current_body: list[str] = []

    def flush():
        if current_title is None:
            return
        body_text = "\n".join(current_body).strip()
        sections.append((current_title, body_text))

    for raw in filtered:
        line = raw.rstrip()
        if line.lstrip().startswith("## "):
            # New section.
            flush()
            current_title = line.lstrip()[3:].strip()
            current_body = []
        else:
            if current_title is None:
                # Ignore preamble lines before the first heading.
                continue
            current_body.append(line)
    flush()

    # Map section titles to colors with light backgrounds suitable for email.
    def section_styles(title: str) -> dict[str, str]:
        key = title.lower()
        if "market highlight" in key:
            return {
                "bg": "#eff6ff",
                "border": "#bfdbfe",
                "title": "#2563eb",
                "text": "#0f172a",
            }
        if "key signal" in key:
            return {
                "bg": "#f8fafc",
                "border": "#cbd5e1",
                "title": "#334155",
                "text": "#0f172a",
            }
        if "what to watch" in key:
            return {
                "bg": "#eff6ff",
                "border": "#bfdbfe",
                "title": "#475569",
                "text": "#334155",
            }
        if "risk" in key:
            return {
                "bg": "#fbfcfd",
                "border": "#cbd5e1",
                "title": "#64748b",
                "text": "#334155",
            }
        # Default neutral section with light background.
        return {
            "bg": "#f8fafc",
            "border": "#dbe2ea",
            "title": "#334155",
            "text": "#0f172a",
        }

    def _convert_markdown_table_to_html(text: str) -> str:
        """Convert markdown tables to HTML tables."""
        lines = text.split("\n")
        result_lines = []
        i = 0
        
        while i < len(lines):
            line = lines[i].strip()
            
            # Check if this line looks like a table row (contains |)
            if "|" in line and i + 1 < len(lines):
                next_line = lines[i + 1].strip()
                
                # Check if next line is a separator (contains | and -)
                if "|" in next_line and "-" in next_line:
                    # This is a table header
                    table_lines = [line]
                    i += 2  # Skip separator line
                    
                    # Collect table body rows
                    while i < len(lines) and "|" in lines[i]:
                        table_lines.append(lines[i].strip())
                        i += 1
                    
                    # Convert to HTML table
                    if table_lines:
                        table_html = _build_html_table(table_lines)
                        result_lines.append(table_html)
                    continue
            
            result_lines.append(line)
            i += 1
        
        return "\n".join(result_lines)
    
    def _build_html_table(table_lines: list[str]) -> str:
        """Build an HTML table from markdown table lines."""
        if not table_lines:
            return ""
        
        # Parse header
        header_cells = [cell.strip() for cell in table_lines[0].split("|") if cell.strip()]
        
        # Parse body rows
        body_rows = []
        for line in table_lines[1:]:
            cells = [cell.strip() for cell in line.split("|") if cell.strip()]
            if cells:
                body_rows.append(cells)
        
        # Build HTML
        table_style = (
            "width:100%;border-collapse:collapse;margin:8px 0;"
            "font-size:12px;background:#ffffff;border:1px solid #e2e8f0;"
        )
        th_style = (
            "padding:8px 10px;text-align:left;background:#f1f5f9;"
            "border-bottom:2px solid #cbd5e1;font-weight:600;color:#334155;"
        )
        td_style = (
            "padding:8px 10px;border-bottom:1px solid #e2e8f0;color:#0f172a;"
        )
        
        html_parts = [f'<table style="{table_style}">']
        
        # Header
        html_parts.append("<thead><tr>")
        for cell in header_cells:
            html_parts.append(f'<th style="{th_style}">{cell}</th>')
        html_parts.append("</tr></thead>")
        
        # Body
        html_parts.append("<tbody>")
        for row in body_rows:
            html_parts.append("<tr>")
            for cell in row:
                html_parts.append(f'<td style="{td_style}">{cell}</td>')
            html_parts.append("</tr>")
        html_parts.append("</tbody>")
        
        html_parts.append("</table>")
        return "".join(html_parts)

    html_sections: list[str] = []
    for title, body in sections:
        styles = section_styles(title)
        escaped_title = title  # already escaped with the rest of the line
        
        # Convert markdown lists to HTML first
        body_with_lists = _convert_markdown_lists_to_html(body)
        # Then convert markdown tables to HTML
        body_with_tables = _convert_markdown_table_to_html(body_with_lists)
        
        # Process the body (text was escaped up front): convert inline markdown and
        # keep the table/list HTML our converters wrote
        body_parts = []
        for part in body_with_tables.split("\n"):
            part_stripped = part.strip()
            if part_stripped.startswith("<table") or part_stripped.startswith("<ul") or part_stripped.startswith("<li"):
                # This is HTML (table or list), keep as-is
                body_parts.append(part)
            elif "</table>" in part or "</ul>" in part or "</li>" in part:
                body_parts.append(part)
            elif body_parts and (body_parts[-1].strip().startswith("<table") or body_parts[-1].strip().startswith("<ul")) and not ("</table>" in body_parts[-1] or "</ul>" in body_parts[-1]):
                # Inside a table or list, keep accumulating
                body_parts[-1] += "\n" + part
            else:
                # Regular text (already escaped): convert inline markdown
                if part.strip():
                    body_parts.append(_convert_inline_markdown_to_html(part))
        
        body_html = "<br>".join(body_parts)
        
        html_sections.append(
            (
                f"<div style=\"margin:0 0 20px;\">"
                f"<p style=\"margin:0 0 8px;font-size:13px;font-weight:700;"
                f"letter-spacing:0.08em;text-transform:uppercase;color:#64748b;\">"
                f"{escaped_title}</p>"
                f"<div style=\"font-size:14px;line-height:1.8;color:#0f172a;\">"
                f"{body_html}</div></div>"
            )
        )

    return "".join(html_sections)
