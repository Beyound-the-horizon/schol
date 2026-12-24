import os
import time
from typing import Any

try:
    from core.tools.catalog_reader import fetch_curated_scholarships
    from core.tools.db import clear_failure, record_failure, select_daily_batch
    from core.agents.errors import ModelUnavailable, QuotaExhausted, SearchProviderUnavailable
    from core.agents.models import describe_models
    from core.agents.researcher import research_scholarship
    from core.agents.structurer import structure_scholarship
    from core.agents.writer import write_scholarship
except ImportError:
    from tools.catalog_reader import fetch_curated_scholarships
    from tools.db import clear_failure, record_failure, select_daily_batch
    from agents.errors import ModelUnavailable, QuotaExhausted, SearchProviderUnavailable
    from agents.models import describe_models
    from agents.researcher import research_scholarship
    from agents.structurer import structure_scholarship
    from agents.writer import write_scholarship


def run_autonomous_cycle(doc_url: str | None = None, limit: int = 5) -> dict[str, Any]:
    """
    Executes a complete autonomous batch cycle:
    1. Fetches the live curated numbered list from the online Google Doc.
    2. Selects up to `limit` scholarships (prioritizing new entries, then oldest verified).
    3. Iterates through each scholarship:
       Researcher (Tavily search + Gemini) -> Structurer (Schema + Pydantic) -> Writer (Supabase).
    4. Provides fault-isolated execution with a complete audit summary.
    """
    print("\n=======================================================")
    print("[START] Starting Autonomous Scholarship Research Cycle")
    print(f"[MODEL] {describe_models()}")
    print("=======================================================\n")

    # Read live online catalog
    catalog = fetch_curated_scholarships(doc_url=doc_url)
    print(f"[CATALOG] Loaded {len(catalog)} total scholarships from curated registry.")

    # Queue selection & deduplication
    batch = select_daily_batch(catalog, limit=limit)
    if not batch:
        print("[QUEUE] No eligible candidates to process today.")
        return {"status": "idle", "message": "Queue is empty."}

    print(f"[TARGETS] Selected today's batch of {len(batch)} scholarships:")
    for idx, item in enumerate(batch, 1):
        status_label = "NEW" if item["is_new"] else f"REFRESH (last: {item['last_verified_at']})"
        print(f"  {idx}. {item['target_name']} [{status_label}]")

    print("\n-------------------------------------------------------")

    results = []
    created_count = 0
    updated_count = 0
    failed_count = 0
    consecutive_model_unavailable = 0
    aborted: str | None = None

    # Execute pipeline per scholarship with fault isolation
    for idx, target in enumerate(batch, 1):
        target_name = target["target_name"]
        print(f"\n[{idx}/{len(batch)}] Processing: {target_name}...")

        try:
            # 1. Researcher Agent
            print("  [1/3 Researcher] Searching the web through Tavily for official details...")
            research_data = research_scholarship(target_name)
            sources_found = len(research_data.get("sources", []))
            print(f"        Found {sources_found} search results.")

            # 2. Structurer Agent
            print("  [2/3 Structurer] Extracting schema and validating Pydantic constraints...")
            structured_record = structure_scholarship(research_data)
            if not structured_record:
                print("        [FAILED] Validation failed: insufficient verified data.")
                failed_count += 1
                consecutive_model_unavailable = 0
                record_failure(target_name)
                results.append({"name": target_name, "status": "validation_failed"})
                continue

            # 3. Writer Agent
            print(f"  [3/3 Writer] Persisting '{structured_record.name}' to Supabase...")
            write_result = write_scholarship(structured_record)
            write_status = write_result.get("status")
            consecutive_model_unavailable = 0

            if write_status == "created":
                created_count += 1
                clear_failure(target_name)
                print(f"        [SUCCESS] Created new row (ID: {write_result.get('id')}).")
            elif write_status == "updated":
                updated_count += 1
                clear_failure(target_name)
                print(f"        [SUCCESS] Refreshed existing row (ID: {write_result.get('id')}).")
            else:
                failed_count += 1
                record_failure(target_name)
                print(f"        [REJECTED] Save rejected: {write_result.get('reason')}")

            results.append({
                "name": target_name,
                "status": write_status,
                "db_id": write_result.get("id"),
                "official_url": write_result.get("official_url"),
            })

            # Rate limit pacing between items to prevent hitting Gemini RPM limits
            delay = int(os.getenv("AGENT_DELAY_SECONDS", "3"))
            if idx < len(batch):
                time.sleep(delay)

        except QuotaExhausted as e:
            failed_count += 1
            aborted = "quota_exhausted"
            skipped = len(batch) - idx
            results.append({"name": target_name, "status": "quota_exhausted", "error": str(e)})
            print(f"  [QUOTA] Gemini quota exhausted, aborting cycle: {e}")
            print(f"  [QUOTA] Skipping remaining {skipped} item(s) in this batch.")
            break
        except SearchProviderUnavailable as e:
            failed_count += 1
            aborted = "search_provider_unavailable"
            skipped = len(batch) - idx
            results.append({"name": target_name, "status": "search_unavailable", "error": str(e)})
            print(f"  [SEARCH] Search provider unavailable, aborting cycle: {e}")
            print(f"  [SEARCH] Skipping remaining {skipped} item(s) in this batch.")
            break
        except ModelUnavailable as e:
            failed_count += 1
            consecutive_model_unavailable += 1
            results.append({"name": target_name, "status": "model_unavailable", "error": str(e)})
            print(f"  [MODEL] Gemini unavailable for '{target_name}', not a validation failure: {e}")
            if consecutive_model_unavailable >= 2:
                aborted = "model_unavailable"
                skipped = len(batch) - idx
                print(f"  [MODEL] {consecutive_model_unavailable} consecutive ModelUnavailable errors, aborting cycle.")
                print(f"  [MODEL] Skipping remaining {skipped} item(s) in this batch.")
                break
        except Exception as e:
            failed_count += 1
            consecutive_model_unavailable = 0
            record_failure(target_name)
            print(f"  [ERROR] Error processing '{target_name}': {type(e).__name__}: {e}")
            results.append({"name": target_name, "status": "error", "error": str(e)})
            # Cooling off on error to recover from any API quota or network blip
            time.sleep(int(os.getenv("AGENT_ERROR_DELAY_SECONDS", "5")))

    summary: dict[str, Any] = {
        "total_catalog": len(catalog),
        "batch_size": len(batch),
        "created": created_count,
        "updated": updated_count,
        "failed": failed_count,
        "details": results,
    }
    if aborted:
        summary["aborted"] = aborted

    print("\n=======================================================")
    print("[COMPLETED] Autonomous Cycle Completed!")
    print(f"Summary: {created_count} Created, {updated_count} Updated, {failed_count} Failed/Rejected.")
    print("=======================================================\n")

    return summary
