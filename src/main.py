import os
import sys
import logging
import traceback
import datetime
from config import INBOX_DIR
from scheduler import scan_inbox, mark_task_completed, mark_task_failed
from extractor import process_url_or_path
from ai_engine import generate_structured_json, generate_deep_structured_json
from template_engine import render_and_save
from project_explorer import explore_and_save
from daily_digest import generate_and_save_digest
from idea_to_project import process_ideas_to_projects
from anki_generator import process_anki_generation
from skill_merger import process_skill_merging
from auto_linker import process_auto_linking
from spaced_review import process_spaced_review
from open_questions_processor import process_answered_questions, generate_weekly_cognitive_report
from conflict_cleaner import process_conflict_resolution
import uvicorn
import threading
from apscheduler.schedulers.background import BackgroundScheduler
from laap_agent.api import app as laap_app
from laap_agent.engine import run_daily_simulation
from rss_filter import process_daily_rss_feeds
from asset_radar import process_asset_radar
from polar_star_dashboard import generate_dashboard
from aura_memory.api import router as aura_memory_router
from aura_memory.engine import get_engine

# Unify AuraMemory into FastAPI server
laap_app.include_router(aura_memory_router)

# Configure logging: full detail to file, only important messages to console
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log_dir = os.getenv("LOG_DIR", os.path.join(project_root, "AI brain log"))
os.makedirs(log_dir, exist_ok=True)
current_date = datetime.date.today().strftime("%Y-%m-%d")
log_file_path = os.path.join(log_dir, f"{current_date}.log")

file_handler = logging.FileHandler(log_file_path, encoding="utf-8")
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))

console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))

# Force root logger configuration to bypass module basicConfig blocks
root_logger = logging.getLogger()
for h in root_logger.handlers[:]:
    root_logger.removeHandler(h)
root_logger.addHandler(console_handler)
root_logger.addHandler(file_handler)
root_logger.setLevel(logging.INFO)

# Silence noisy third-party loggers
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("google_genai").setLevel(logging.WARNING)
logging.getLogger("yt_dlp").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

def process_task(task: dict):
    file_path = task['file_path']
    payload = task['payload']
    
    logger.info(f"Processing task from {os.path.basename(file_path)}: {payload}")
    
    # ------------------ FEYNMAN JUICER INTEGRATION ------------------
    import re
    url_match = re.search(r'(https?://[^\s]+)', payload)
    target = url_match.group(1) if url_match else payload
    video_domains = ["youtube.com", "youtu.be", "douyin.com", "v.douyin.com", "bilibili.com", "b23.tv"]
    
    if any(d in target for d in video_domains):
        logger.info("🎬 Video detected! Routing to Feynman-Juicer Multi-modal Pipeline...")
        from feynman_juicer.media_extractor import MediaExtractor
        from feynman_juicer.juicer_engine import JuicerEngine
        from config import SKILLS_DIR
        
        try:
            extractor = MediaExtractor()
            engine = JuicerEngine()
            
            # 1. Physical Extraction
            audio_path = extractor.download_audio(target)
            
            # 2. Multi-modal Juicing
            data = engine.juice_audio(audio_path)
            
            # 3. Rendering
            md_content = engine.render_obsidian_card(data, target)
            safe_title = "".join(c for c in data.get('title', 'Untitled') if c.isalnum() or c in (' ', '-', '_')).strip()
            
            out_file = os.path.join(SKILLS_DIR, f"{safe_title}.md")
            os.makedirs(os.path.dirname(out_file), exist_ok=True)
            
            with open(out_file, 'w', encoding='utf-8') as f:
                f.write(md_content)
                
            logger.info(f"✅ Feynman-Juicer generated: {out_file}")

            # Phase 2.5: Direct Telegram push (single unified hook in main.py; non-blocking)
            try:
                from telegram_notify import notify_new_card_async
                notify_new_card_async(out_file, card_data=data, source="inbox", source_url=target)
            except Exception as notify_err:
                logger.error(f"Feynman-Juicer card push failed (non-fatal): {notify_err}")
            
            # Cleanup
            if os.path.exists(audio_path):
                os.remove(audio_path)
                
            # 4. Update Original Task State
            return mark_task_completed(file_path, task['original_line'])
            
        except Exception as e:
            logger.error(f"Feynman Juicer failed for {target}: {e}")
            mark_task_failed(file_path, task['original_line'], tag="#Failed")
            return False
    # ----------------------------------------------------------------
    
    # 1. Extraction
    try:
        raw_text = process_url_or_path(payload)
        logger.info(f"Successfully extracted {len(raw_text)} characters of text.")
    except Exception as e:
        logger.error(f"Failed to extract content for {payload}: {e}")
        logger.debug(traceback.format_exc())
        mark_task_failed(file_path, task['original_line'], tag="#Failed")
        return False
        
    # 2. AI Structuring
    try:
        context_tag = os.path.basename(file_path)
        if len(raw_text) >= 20000:
            logger.info(f"Text is MASSIVE ({len(raw_text)} chars). Using Map-Reduce MOC structuring...")
            structured_data = generate_moc_structured_json(raw_text, context_tag=context_tag)
        elif len(raw_text) >= 8000:
            logger.info(f"Text is long ({len(raw_text)} chars). Using deep structuring...")
            structured_data = generate_deep_structured_json(raw_text, context_tag=context_tag)
        else:
            logger.info(f"Text is short ({len(raw_text)} chars). Using fast structuring...")
            structured_data = generate_structured_json(raw_text, context_tag=context_tag)
        logger.info(f"Successfully structured JSON: {structured_data.get('title')}")
    except Exception as e:
        logger.error(f"Failed to structure content using AI: {e}")
        logger.debug(traceback.format_exc())
        mark_task_failed(file_path, task['original_line'], tag="#Failed")
        return False
        
    # 3. Templating & Saving
    try:
        saved_path = render_and_save(structured_data)
        logger.info(f"Successfully saved to {saved_path}")
        from config import SKILLS_DIR
        if saved_path and os.path.normcase(os.path.dirname(os.path.abspath(saved_path))) == os.path.normcase(os.path.abspath(SKILLS_DIR)):
            try:
                from telegram_notify import notify_new_card_async
                notify_new_card_async(
                    saved_path,
                    card_data=structured_data,
                    source="inbox",
                    source_url=target if url_match else None,
                )
            except Exception as notify_err:
                logger.error(f"Inbox card push failed (non-fatal): {notify_err}")
    except Exception as e:
        logger.error(f"Failed to render and save template: {e}")
        logger.debug(traceback.format_exc())
        mark_task_failed(file_path, task['original_line'], tag="#Failed")
        return False
        
    # 4. Update Original Task State
    success = mark_task_completed(file_path, task['original_line'])
    return success

def run_pipeline():
    logger.info("Starting Obsidian AI Brain Engine Pipeline...")
    aura_engine = get_engine()
    today = datetime.date.today()
    today_str = today.strftime("%Y-%m-%d")
    today_compact = today.strftime("%Y%m%d")
    from config import OBSIDIAN_BASE_PATH, LAAP_FEEDBACK_DIR, POLAR_STAR_DIR, get_pipeline_config

    cfg = get_pipeline_config()
    executed_phases: list[str] = []
    skipped_phases: list[str] = []

    # Phase 0: Resolve Google Drive conflicts (Lightweight, every cycle)
    try:
        process_conflict_resolution()
        executed_phases.append("Phase 0 ConflictCleaner")
    except Exception as e:
        logger.error(f"Conflict resolution failed: {e}")
        logger.debug(traceback.format_exc())

    # Phase 1: Process pending inbox tasks (Every cycle)
    tasks = scan_inbox(INBOX_DIR)
    executed_phases.append(f"Phase 1 Inbox({len(tasks)} tasks)")
    if not tasks:
        logger.debug("No pending tasks found in Inbox.")
    else:
        logger.info(f"Found {len(tasks)} pending tasks in Inbox.")
        success_count = 0
        for task in tasks:
            if process_task(task):
                success_count += 1
        logger.info(f"Finished processing Inbox: {success_count}/{len(tasks)} handled.")

    # Phase 1.5 (v2.5): Polling fallback for unpushed new skill cards (first deploy seeds existing cards)
    try:
        from config import SKILLS_DIR
        from telegram_notify import poll_new_cards
        poll_stats = poll_new_cards(SKILLS_DIR)
        if poll_stats.get("single") or poll_stats.get("merged"):
            logger.info(f"📲 Card push poll fallback: {poll_stats}")
    except Exception as e:
        logger.error(f"Card push polling fallback failed (non-fatal): {e}")

    # Phase 2: Convert ideas to projects (v2 default: enabled, weekly interval_days=7)
    if not cfg["enable_idea_to_project"]:
        logger.info("💡 Skipping Phase 2 Idea-to-Project (ENABLE_IDEA_TO_PROJECT=false).")
        skipped_phases.append("Phase 2 IdeaToProject (ENABLE_IDEA_TO_PROJECT=false)")
    elif not aura_engine.should_run_task("idea_to_project", interval_days=cfg["idea_to_project_interval_days"]):
        logger.info(
            f"💡 Skipping Phase 2 Idea-to-Project (ran within {cfg['idea_to_project_interval_days']}d)."
        )
        skipped_phases.append(
            f"Phase 2 IdeaToProject (interval<{cfg['idea_to_project_interval_days']}d)"
        )
    else:
        try:
            process_ideas_to_projects()
            aura_engine.record_task_run("idea_to_project")
            executed_phases.append("Phase 2 IdeaToProject")
        except Exception as e:
            logger.error(f"Idea conversion failed: {e}")
            logger.debug(traceback.format_exc())

    # Phase 3: Anki card generation (v2 default: OFF; run manually if needed)
    if not cfg["enable_anki"]:
        logger.info("🃏 Skipping Phase 3 Anki generation (ENABLE_ANKI=false).")
        skipped_phases.append("Phase 3 Anki (ENABLE_ANKI=false)")
    else:
        try:
            process_anki_generation()
            executed_phases.append("Phase 3 Anki")
        except Exception as e:
            logger.error(f"Anki generation failed: {e}")
            logger.debug(traceback.format_exc())

    # Phase 4: Knowledge digest (v2 default: weekly every >=7 days, catch-up on any day if missed; flip ENABLE_WEEKLY_DIGEST=false for v1 daily)
    if cfg["enable_weekly_digest"]:
        weekly_digest_path = os.path.join(
            OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每日复盘", f"知识周报_{today_str}.md"
        )
        if os.path.exists(weekly_digest_path) or not aura_engine.should_run_task("weekly_digest", interval_days=7):
            logger.info("📰 Skipping Phase 4 Weekly Digest (generated within 7 days).")
            skipped_phases.append("Phase 4 WeeklyDigest (interval<7d)")
        else:
            try:
                logger.info("📰 Generating weekly knowledge digest (days=7)...")
                res = generate_and_save_digest(days=7, weekly=True)
                if res:
                    aura_engine.record_task_run("weekly_digest")
                    logger.info(f"📰 Weekly digest saved: {res}")
                executed_phases.append("Phase 4 WeeklyDigest")
            except Exception as e:
                logger.error(f"Weekly digest generation failed: {e}")
                logger.debug(traceback.format_exc())
    else:
        digest_path = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每日复盘", f"知识日报_{today_str}.md")
        if not os.path.exists(digest_path) and aura_engine.should_run_task("daily_digest", interval_days=1):
            try:
                logger.info("📰 Generating daily knowledge digest (v1 mode, first run today)...")
                res = generate_and_save_digest(days=1, weekly=False)
                if res:
                    aura_engine.record_task_run("daily_digest")
                    logger.info(f"📰 Daily digest saved: {res}")
                executed_phases.append("Phase 4 DailyDigest")
            except Exception as e:
                logger.error(f"Daily digest generation failed: {e}")
                logger.debug(traceback.format_exc())
        else:
            logger.info("📰 Daily digest already generated today, skipping.")
            skipped_phases.append("Phase 4 DailyDigest (already generated today)")

    # Phase 5: Explore project ideas automatically (v2 default: OFF)
    if not cfg["enable_project_explorer"]:
        logger.info("🔍 Skipping Phase 5 Project Explorer (ENABLE_PROJECT_EXPLORER=false).")
        skipped_phases.append("Phase 5 ProjectExplorer (ENABLE_PROJECT_EXPLORER=false)")
    else:
        project_explore_path = os.path.join(OBSIDIAN_BASE_PATH, "02 项目库_Projects", f"Python自动化项目探索_{today_compact}.md")
        if not os.path.exists(project_explore_path) and aura_engine.should_run_task("project_explorer", interval_days=1):
            try:
                logger.info("🔍 Starting project exploration (first run today)...")
                result = explore_and_save()
                if result:
                    aura_engine.record_task_run("project_explorer")
                    logger.info(f"🚀 Project exploration complete: {result}")
                executed_phases.append("Phase 5 ProjectExplorer")
            except Exception as e:
                logger.error(f"Project exploration failed: {e}")
                logger.debug(traceback.format_exc())
        else:
            logger.info("🔍 Project exploration already generated today, skipping.")
            skipped_phases.append("Phase 5 ProjectExplorer (already generated today)")

    # Phase 6: Merge similar skills in the library (v2 default: every 14 days)
    sm_interval = cfg["skill_merger_interval_days"]
    if aura_engine.should_run_task("skill_merger", interval_days=sm_interval):
        try:
            logger.info(f"🔄 Running periodic skill library deduplication (interval={sm_interval}d)...")
            process_skill_merging()
            aura_engine.record_task_run("skill_merger")
            executed_phases.append("Phase 6 SkillMerger")
        except Exception as e:
            logger.error(f"Skill merging failed: {e}")
            logger.debug(traceback.format_exc())
    else:
        logger.info(f"🔄 Skill merging was run recently (<{sm_interval} days), skipping.")
        skipped_phases.append(f"Phase 6 SkillMerger (interval<{sm_interval}d)")

    # Phase 7: Auto-link knowledge cards with [[双链]] (v2 default: every 7 days)
    al_interval = cfg["auto_linker_interval_days"]
    if aura_engine.should_run_task("auto_linker", interval_days=al_interval):
        try:
            logger.info(f"🌐 Running knowledge graph auto-linking (interval={al_interval}d)...")
            process_auto_linking()
            aura_engine.record_task_run("auto_linker")
            executed_phases.append("Phase 7 AutoLinker")
        except Exception as e:
            logger.error(f"Auto-linking failed: {e}")
            logger.debug(traceback.format_exc())
    else:
        logger.info(f"🌐 Knowledge graph auto-linking ran recently (<{al_interval} days), skipping.")
        skipped_phases.append(f"Phase 7 AutoLinker (interval<{al_interval}d)")

    # Phase 8: Spaced repetition review scheduler (Daily, cap via MAX_DAILY_REVIEWS, v2 default=1)
    review_path = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每日复习", f"间隔复习_{today_str}.md")
    if not os.path.exists(review_path) and aura_engine.should_run_task("spaced_review", interval_days=1):
        try:
            logger.info(f"🧠 Running Spaced Repetition Scheduler (cap={cfg['max_daily_reviews']})...")
            res = process_spaced_review()
            if res:
                aura_engine.record_task_run("spaced_review")
            executed_phases.append("Phase 8 SpacedReview")
        except Exception as e:
            logger.error(f"Spaced review failed: {e}")
            logger.debug(traceback.format_exc())
    else:
        logger.info("🧠 SM-2 review checklist already generated today, skipping.")
        skipped_phases.append("Phase 8 SpacedReview (already generated today)")

    # Phase 9: Process answered open questions into Insights (Every cycle, user-triggered)
    try:
        logger.info("💡 Scanning for answered Open Questions...")
        process_answered_questions()
        executed_phases.append("Phase 9 OpenQuestions")
    except Exception as e:
        logger.error(f"Open questions processing failed: {e}")
        logger.debug(traceback.format_exc())

    # Phase 10: Weekly Cognitive Report (Periodic: Mondays, once per week)
    if today.weekday() == 0 and aura_engine.should_run_task("weekly_report", interval_days=6):
        try:
            logger.info("📅 Today is Monday! Generating Weekly Cognitive Report...")
            generate_weekly_cognitive_report()
            aura_engine.record_task_run("weekly_report")
            executed_phases.append("Phase 10 WeeklyReport")
        except Exception as e:
            logger.error(f"Weekly report generation failed: {e}")
            logger.debug(traceback.format_exc())
    else:
        skipped_phases.append("Phase 10 WeeklyReport (not Monday or already run)")

    # Phase 12: Digital Lifeform (LAAP) Simulation (v2 default: OFF)
    if not cfg["enable_laap"]:
        logger.info("🧬 Skipping Phase 12 LAAP Simulation (ENABLE_LAAP=false).")
        skipped_phases.append("Phase 12 LAAP (ENABLE_LAAP=false)")
    else:
        laap_card = os.path.join(LAAP_FEEDBACK_DIR, f"🧬 分身推演报告_{today_str}.md")
        if not os.path.exists(laap_card) and aura_engine.should_run_task("laap_simulation", interval_days=1):
            try:
                logger.info("🧬 Running Personal LAAP Agent Forward Simulation (first run today)...")
                run_daily_simulation()
                aura_engine.record_task_run("laap_simulation")
                executed_phases.append("Phase 12 LAAP")
            except Exception as e:
                logger.error(f"LAAP Agent simulation failed: {e}")
                logger.debug(traceback.format_exc())
        else:
            logger.info("🧬 LAAP simulation already generated today, skipping.")
            skipped_phases.append("Phase 12 LAAP (already generated today)")

    # Phase 13.5: Auto SDD CodeGen (Only if #SDD_Pending exists)
    try:
        from sdd_agent import auto_process_pending_specs
        auto_process_pending_specs()
        executed_phases.append("Phase 13.5 SDD")
    except ImportError:
        skipped_phases.append("Phase 13.5 SDD (not installed)")
    except Exception as e:
        logger.error(f"Auto SDD CodeGen failed: {e}")
        logger.debug(traceback.format_exc())

    # Phase 14: Asset Radar (v2 default: OFF)
    if not cfg["enable_asset_radar"]:
        logger.info("📡 Skipping Phase 14 Asset Radar (ENABLE_ASSET_RADAR=false).")
        skipped_phases.append("Phase 14 AssetRadar (ENABLE_ASSET_RADAR=false)")
    else:
        try:
            process_asset_radar()
            executed_phases.append("Phase 14 AssetRadar")
        except Exception as e:
            logger.error(f"Asset Radar failed: {e}")
            logger.debug(traceback.format_exc())

    # Phase 15: Polar Star Dashboard (v2 default: every 7 days)
    ps_interval = cfg["polar_star_interval_days"]
    dashboard_path = os.path.join(POLAR_STAR_DIR, "北极星监控看板.md")
    dashboard_updated_today = False
    if os.path.exists(dashboard_path):
        mtime_date = datetime.datetime.fromtimestamp(os.path.getmtime(dashboard_path)).strftime("%Y-%m-%d")
        if mtime_date == today_str:
            dashboard_updated_today = True

    if not dashboard_updated_today and aura_engine.should_run_task("polar_star_dashboard", interval_days=ps_interval):
        try:
            logger.info(f"🧭 Running North Star Dashboard Generator (interval={ps_interval}d)...")
            generate_dashboard()
            aura_engine.record_task_run("polar_star_dashboard")
            executed_phases.append("Phase 15 PolarStar")
        except Exception as e:
            logger.error(f"North Star Dashboard generation failed: {e}")
            logger.debug(traceback.format_exc())
    else:
        logger.info(f"🧭 North Star Dashboard ran recently (<{ps_interval} days), skipping.")
        skipped_phases.append(f"Phase 15 PolarStar (interval<{ps_interval}d)")

    logger.info(
        f"📋 Pipeline summary | executed=[{', '.join(executed_phases)}] | skipped=[{', '.join(skipped_phases)}]"
    )
    logger.info("Obsidian AI Brain Engine Pipeline Finished.")


def start_pipeline_in_background():
    """Run the pipeline immediately in a separate thread so it doesn't block the server startup."""
    threading.Thread(target=run_pipeline, daemon=True).start()

def main():
    from config import format_startup_config_summary
    logger.info("Starting Obsidian AI Brain Engine with AuraMemory & LAAP Sidecar...")
    logger.info(format_startup_config_summary(resolve_bot_username=True))
    
    # 0. Start AuraMemory Engine & Watcher
    aura_engine = get_engine()
    # Register full task pipeline for real-time event-driven processing
    aura_engine.inbox_worker.set_task_processor(process_task)
    try:
        aura_engine.start()
    except Exception as e:
        logger.error(f"Failed to start AuraMemory Engine: {e}")

    
    # 1. Setup Scheduler
    scheduler = BackgroundScheduler()
    # Run pipeline every 2 hours
    scheduler.add_job(run_pipeline, 'interval', hours=2)
    scheduler.start()
    
    # 2. Run pipeline once on startup
    start_pipeline_in_background()
    
    # (Telegram bots are now running separately on Lightsail)
    # 4. Start Unified FastAPI Server (Port 8888, localhost-only)
    logger.info("🚀 Starting Unified AuraMemory & LAAP Server on 127.0.0.1:8888...")
    try:
        uvicorn.run(laap_app, host="127.0.0.1", port=8888, log_level="info")
    finally:
        aura_engine.stop()

if __name__ == "__main__":
    main()
