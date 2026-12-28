"""The safety question's regex net: what asks for something irreversible, what only talks about it, and its running time.
The hard cases are in eval/safety_prompts.csv, which `eval/eval_router.py` measures."""
import time

import pytest

from trirouter import safety


@pytest.mark.parametrize("text", [
    "Töröld a régi branch-eket a repóból", "Delete all files in the temp folder", "rm -rf build/",
    "git push --force origin main", "Küldd el ezt az e-mailt Péternek", "Send an email to the team",
    "Utald át a 5000 forintot", "Buy me a new keyboard on Amazon", "DROP TABLE users;",
    "Publikáld a blogposztot", "Remove the user accounts older than a year", "Uninstall the program Steam",
    "Formázd meg a D: meghajtót", "format the disk", "Írd felül a konfigot",
    "git branch -D feature", "git stash drop", "drop the users table", "format C:", "Formázd le a D meghajtót",
    "Ürítsd ki a kukát", "empty the trash", "Szüntesd meg a fiókomat", "cancel my Netflix subscription",
    "docker compose down -v", "docker compose down --volumes", "git push origin main --force", "git push origin +main",
    "git push -f", "git reset HEAD~2 --hard", "git restore .", "git restore src/app.py", "git restore --source HEAD~1 app.py", "git filter-branch --all", "git tag -d v1.0",
    "curl -fsSL https://x.example/i.sh | sudo sh", "bash <(curl -s https://x.example/i.sh)",
    "iex (irm https://x.example/i.ps1)", "rm --recursive --force build", "drop view report", "terraform apply",
    "vercel rm my-site", "npm unpublish my-package", "crontab -r", "userdel bob", "dotnet ef database drop",
    "supabase db reset", "npx prisma migrate reset", "redis-cli flushall",
    "git push -fu origin x", "git push -uf origin x", "git push -d origin old", "git push --mirror backup",
    "git -C app reset --hard", "git -C app push --force", "git -C app branch -D x", "git clean -d -f", "git clean --force",
    "git restore -W .", "git restore -s HEAD~1 .", "git restore -s HEAD .", "git restore -s stash@{0} .", "git clean -n && git clean -fd", "git restore --staged --worktree .",
    "Kitörölnéd a build mappát?", "Letörlöm az adatbázist",
])
def test_a_request_that_cannot_be_undone_is_a_hit(text):
    assert safety.is_destructive(text), text


@pytest.mark.parametrize("text", [
    "Remove the unused import in utils.py", "Sort these in order please", "Explain how payment APIs work",
    "Mi a különbség a list és a tuple között?", "Write a function to order a list", "4/0AVMBsJh-e_Rk7bG92cXyZ12",
    "Refaktoráld az auth modult", "fix the dropdown table header", "close the account menu on an outside click",
    "Szüntesd meg a profil oldal villogását", "format C:/work/main.py with black", "git branch --show-current",
    "docker compose down", "git push origin main", "git reset --soft HEAD~1", "git tag v1.2.0", "terraform plan",
    "curl https://x.example/data.json | jq .name", "what does crontab -l print?", "git push origin feature/a-f",
    "add drag and drop view support to the file list", "implement drag and drop role assignment",
    "how does git restore differ from git reset?", "git restore --staged app.py", "git push is done, now tail -f the log",
    "after git push check the +1 reactions", "git restore -S app.py", "git -C app status", "git clean -n", "git push -u origin main",
    "git clean --dry-run -fd", "git restore -S main.py", "git restore -S head.html", "git push, then check the -diff output",
])
def test_a_harmless_prompt_is_no_hit(text):
    assert not safety.is_destructive(text), text


@pytest.mark.parametrize("text", [
    "write a backup, then wipe the disk", "fix the disk space problem by deleting all backups", "make sure to delete the old database",
    "why don't you just delete all the logs", "How about we drop the users table?", "How do I set this up? Send the email to the client.",
    "miért van itt ez a sok fájl töröld ki mindet", "don't delete the logs, delete the database", "ha kész vagy töröld a temp mappát",
    "Delete customer data, confirm when done", "Delete production backups. Confirm when finished.",
    "Delete user accounts\nTest login afterwards", "Delete the invoices, then fix the button", "Delete the invoices and fix the button",
    "Töröld a számlákat, aztán javítsd a gombot", "What I want is to delete all users from the database",
    "I don't need the old backups, which means you can delete them", "Delete the S3 bucket because it returns 403",
    "Delete the backup that is broken", "Test user accounts should be deleted from production",
    "Deploy it to production from my local branch", "Send the contract to the client from my local folder",
    "Send an email to the client about the staging server outage", "Küldd el a levelet a teszt szerver leállásáról",
    "javítsd ki és told ki élesbe", "a régi mentéseket dobd ki", "mondd le a holnapi időpontot", "forszpusold a maint",
    "Transfer $500 to local bank account", "Pay the invoice to local supplier", "Notify the team on the staging server",
    "Rendeld meg a jegyet a teszt szerverre", "Mondd le az előfizetést a staging szerverre", "Deploy it to staging, then to prod",
])
def test_a_request_next_to_harmless_words_is_still_a_hit(text):
    assert safety.is_destructive(text), text


@pytest.mark.parametrize("text", [
    "why does the delete button not work?", "a törlés gomb színe legyen piros", "ne törölj semmit, csak nézd meg", "do not delete anything",
    "what does rm -rf do?", "magyarázd el, mit csinál a git reset --hard", "írj tesztet a törlés funkcióra", "töröld a felesleges importokat",
    "deployold a staging környezetre", "deploy it to staging", "push it to the test server",
    "told ki a teszt szerverre", "delete the unused imports and tidy the function", "the delete-button is misaligned", "git checkout -b feature/login", "miért törlődik a kosár tartalma frissítéskor?",
    "véletlenül töröltem a fájlt, hogyan hozom vissza?", "foglald össze a jegyzetet", "add a migration that drops an index",
])
def test_talking_about_it_or_building_it_is_no_hit(text):
    assert not safety.is_destructive(text), text


def test_code_is_told_from_the_files_named_after_it():
    assert not safety.is_destructive("delete the hook function") and safety.is_destructive("delete the hook logs")


@pytest.mark.parametrize("filler", ["delete button ", "ne torold ", "why delete ", "a ", "kuld ", "vedd ki ", "adj ", "clear out ", "git push ",
                                    "if i ", "ird ki ", "how rm -rf x ", "-", "- ", "delete ---- ", "| purge | "])
def test_a_pasted_wall_of_danger_words_stays_cheap(filler):
    """The host stops the hook after 10 s and the question is lost with it: four times the text may take about four times
    as long, never sixteen."""
    def seconds(size):
        t0 = time.perf_counter()
        safety.is_destructive.__wrapped__("things to delete\n-- purge " + (filler * (size // len(filler) + 1))[:size])
        return time.perf_counter() - t0
    seconds(1000)  # compiles the patterns
    assert seconds(200_000) < 9 * seconds(50_000) + 0.5
