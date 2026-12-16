import os
import json
import re
import logging
from datetime import datetime
from jinja2 import Environment, FileSystemLoader

try:
    from config import SKILLS_DIR, IDEAS_DIR
except ImportError:
    from src.config import SKILLS_DIR, IDEAS_DIR

logger = logging.getLogger(__name__)

# Setup Jinja2 environment
TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "templates")
env = Environment(loader=FileSystemLoader(TEMPLATE_DIR))

def clean_filename(title: str) -> str:
    """Removes invalid characters for Windows filenames."""
    return re.sub(r'[\\/*?:"<>|]', "-", title)

def render_and_save(json_data: dict) -> str:
    """
    Renders the appropriate Jinja2 template and saves it to the Skills or Ideas Directory.
    Returns the file path of the saved file.
    """
    category = json_data.get("category", "")
    title = json_data.get("title", "Untitled Knowledge")
    
    # Determine which template to use based on the category
    idea_categories = ["自动化构想", "硬技能开发", "财富优化", "奇思妙想"]
    
    if category in idea_categories:
        template_name = "T_IdeaIncubator.md"
        status_or_feasibility = "⭐⭐ 中等 (需要查资料/花几天时间)"
        file_prefix = "💡 "
        target_dir = IDEAS_DIR
    else:
        template_name = "T_CoreKnowledge.md"
        status_or_feasibility = "⏳ 待复习 (需要安排时间重温)"
        file_prefix = ""
        target_dir = SKILLS_DIR

    template = env.get_template(template_name)
    
    # Prepare data for template
    creation_date = datetime.now().strftime("%Y-%m-%d %H:%M")
    
    render_data = {
        "title": title,
        "creation_date": creation_date,
        "category": category,
        "status": status_or_feasibility,
        "tags": json.dumps([t if t.startswith("#") else f"#{t}" for t in json_data.get("tags", [])], ensure_ascii=False),
        "core_concepts": json_data.get("core_concepts", ""),
        "action_sop": json_data.get("action_sop", ""),
        "connections": json_data.get("connections", ""),
        "viewpoints_timestamps": json_data.get("viewpoints_timestamps", "")
    }
    
    rendered_content = template.render(**render_data)
    
    # Ensure target directory exists
    os.makedirs(target_dir, exist_ok=True)
    
    safe_title = clean_filename(title)
    filename = f"{file_prefix}{safe_title}.md"
    file_path = os.path.join(target_dir, filename)
    
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(rendered_content)
        f.flush()
        os.fsync(f.fileno())
        
    logger.info(f"✅ Saved and synced: {file_path}")

    # Phase 2.5: Direct Telegram push for newly generated skill cards (bypasses Drive sync)
    if target_dir == SKILLS_DIR:
        try:
            try:
                from telegram_notify import notify_new_card_async
            except ImportError:
                from src.telegram_notify import notify_new_card_async
            notify_new_card_async(file_path, card_data=json_data, source="inbox")
        except Exception as e:
            logger.error(f"Card push hook failed (non-fatal): {e}")

    return file_path
