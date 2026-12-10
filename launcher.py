import asyncio
import csv
import sys
from pathlib import Path
from rich.console import Console
from fast_buyer import execute_buy, log_task
from request_buyer import execute_buy_request
console = Console()

# tasks.csv is read from this script's folder, whatever folder you start it from.
TASKS_CSV = Path(__file__).resolve().parent / "tasks.csv"

async def _run_task(task_id, profile_name, row_url, qty, limit):
    try:
        if await execute_buy_request(task_id, profile_name, row_url, qty, limit):
            return
        log_task(task_id, "Request mode failed — falling back to browser mode.", "warn")
    except Exception as e:
        log_task(task_id, f"Request mode error ({e}) — falling back to browser mode.", "warn")
    await execute_buy(task_id, profile_name, row_url, qty, limit)


def print_banner():
    console.clear()
    banner = """
    [bold red]__    _             ___    ________[/bold red]
    [bold red]/ /   (_)___  ____  /   |  /  _/ __ \\[/bold red]
    [bold red]/ /   / / __ \\/ __ \\/ /| |  / // / / /[/bold red]
    [bold red]/ /___/ / /_/ / / / / ___ |_/ // /_/ /[/bold red]
    [bold red]/_____/_/\\____/_/ /_/_/  |_/___/\\____/[/bold red]
    
    [bold yellow]Desktop Bot v1.0 (LionAIO Replica)[/bold yellow]
    """
    console.print(banner)

async def run_all_tasks():
    # 1. Check if the radar passed a specific URL
    target_url = None
    if "--url" in sys.argv:
        url_index = sys.argv.index("--url")
        if len(sys.argv) > url_index + 1:
            target_url = sys.argv[url_index + 1]
    # Profiles a warm buyer in monitor.py already holds open: leave them alone.
    skip_profiles = {sys.argv[i + 1] for i, a in enumerate(sys.argv[:-1]) if a == "--skip-profile"}

    try:
        with open(TASKS_CSV, mode='r', encoding='utf-8') as f:
            tasks = list(csv.DictReader(f))
    except FileNotFoundError:
        console.print(f"[red]Error: {TASKS_CSV} not found![/red]")
        return

    if not tasks:
        console.print("[red]Error: tasks.csv is empty![/red]")
        return

    async_tasks = []
    for row in tasks:
        # 2. If a target_url was passed, skip everything else
        row_url = (row.get('url') or '').strip()
        if target_url and row_url != target_url.strip():
            continue
        if (row.get('profile_name') or 'chrome_profile').strip() in skip_profiles:
            continue
        # Timed tasks and max-price tasks are bought only by monitor.py's warm
        # buyers: this path can't fire on time or check the checkout total.
        if (row.get('start_time') or '').strip() or (row.get('max_price') or '').strip():
            log_task(row.get('task_id', 'Task ?'), "Has a start_time / max_price: only monitor.py's warm "
                                                   "buyers buy it. Skipped here.", "warn")
            continue

        qty_str = row.get('quantity')
        qty = int(qty_str) if qty_str and qty_str.strip().isdigit() else 1

        limit_str = row.get('limit')
        limit = int(limit_str) if limit_str and limit_str.strip().isdigit() else 1

        async_tasks.append(
            _run_task(
                task_id=row.get('task_id', 'Task ?'),
                profile_name=row.get('profile_name', 'chrome_profile'),
                row_url=row_url,
                qty=qty,
                limit=limit,
            )
        )
    
    if not async_tasks:
        log_task("System", f"No tasks matched the restocked URL. Exiting.", "warn")
        return

    log_task("System", f"Firing {len(async_tasks)} buyers for the restocked item...", "success")
    await asyncio.gather(*async_tasks)

def main():
    # Bypass menu if triggered by monitor.py
    if "--auto" in sys.argv:
        print("\n[System] Auto-mode activated by Radar. Loading tasks...")
        asyncio.run(run_all_tasks())
        return

    # Normal manual menu
    print_banner()
    console.print("[bold]Select site module:[/bold]")
    console.print("[1] Lazada\n[x] Exit")
    
    choice = input("\nSelect: ")
    if choice == "1":
        console.print("[green]Selected Lazada[/green]")
        console.print("[bold]Select task file:[/bold]\n[1] tasks.csv")
        input("\nSelect: ")
        
        console.print("[green]Selected tasks.csv[/green]\n")
        asyncio.run(run_all_tasks())
        
    console.print("\n[dim]Press enter to continue...[/dim]")
    input()

if __name__ == "__main__":
    main()