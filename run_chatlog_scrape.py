"""
Runner for scraping all Threads URLs extracted from the chat log.
Skips users already scraped (output/threads_{username}.json exists).
Skips posts already scraped (data/raw/raw_post_{code}.json exists).
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "output"
RAW_DIR = ROOT / "data" / "raw"

# All user-only links from the chat log (no /post/ path)
ALL_USER_LINKS = [
    "_.yyyiu._",
    "_a___ngel.ying_",
    "_dede_boi_",
    "_mkh26._",
    "_notcas",
    "_randomstuff27",
    "_tsuk1yo",
    "1t5hc",
    "2ovette",
    "999upppp",
    "ace_ust",
    "angel_choyy",
    "assoooo_joker",
    "atygosh.lyy",
    "awayoutown",
    "bata1sbuhtub",
    "bosco.lam.718",
    "c._.0ne",
    "caffeinelifeme",
    "carmenyanggg",
    "cc__alison__07_",
    "cchhww_.yy",
    "chuchu.so.kawaii",
    "cjosiex",
    "crychic32123432",
    "cy_jam19",
    "danny20070721",
    "daydaysleeppp_",
    "dhdock_rhsjx",
    "dormirons",
    "e.cwyan309_",
    "folorn_",
    "fuckdse__",
    "fuiooso.9",
    "funuiyige",
    "godsohea",
    "har._.3131",
    "hate_three_colorbeans",
    "hateheyyl._c",
    "hck__464kenny",
    "homie_is_not_emo",
    "hwy_maybel",
    "i_am_gonna_killmyself",
    "iceeecho_",
    "idkidkidk.28",
    "idungive.af",
    "imightkmssomeday",
    "jeffrey_daily._._",
    "jennyfwy_",
    "johanna_lsy06",
    "katrin_leelee",
    "kblg247",
    "ki_170906",
    "kilig.hui_",
    "kimbelyy_c",
    "kimi0_999",
    "latdma",
    "louisary_",
    "lun_lun1",
    "luvminj0101",
    "lys_hayter_",
    "mmungmou",
    "mtfbttmati",
    "myyy.dailyyy",
    "n.lhc_",
    "nani247777",
    "nei_arm",
    "nihongo_rich54",
    "noiamnotokayy",
    "o_jaxon_o",
    "ocean_yip.03",
    "ohayohhh",
    "oooapie",
    "parkguidelittlegg",
    "poemstitledyouuu",
    "psy9hey",
    "qhrdml",
    "ronnmakk",
    "ry_.li",
    "selene_lys",
    "selfjreflection",
    "still_not_qualified",
    "sunshinentomorrow",
    "t._sann",
    "texas_the_omertosa",
    "thizworldistrash",
    "tobywuhooo",
    "uifmp",
    "usteconpig",
    "weeewillow._.record",
    "yiuuowo",
    "yue7211._.cc",
    "yuetagram_",
    "zyz_12.4",
]

# All post URLs from the chat log (links containing /post/)
ALL_POST_URLS = [
    "https://www.threads.com/@_.c.t.y.a.b.b.y._/post/DSKivedEsuv",
    "https://www.threads.com/@__.lightmeacigarette/post/DSNOVkME-IJ",
    "https://www.threads.com/@__.yuen__/post/DTHWzAAknFE",
    "https://www.threads.com/@_chingyinyinnn/post/DSM_aXKE9z0",
    "https://www.threads.com/@_katrinablue/post/DSMOKUdElmx",
    "https://www.threads.com/@0laurenchen0/post/DSakkq6ibeU",
    "https://www.threads.com/@bibobobibobibibobobibobo/post/DTD2xvMkrpg",
    "https://www.threads.com/@chchingg16/post/DS4byXDiYPO",
    "https://www.threads.com/@dormirons/post/DS-4Bg0E1Q-",
    "https://www.threads.com/@enochhhhhhhhhhh0819/post/DTVROmugXcz",
    "https://www.threads.com/@fionaliu0427/post/DSKzmgLE-lr",
    "https://www.threads.com/@fnff134/post/DT27LcHkiBN",
    "https://www.threads.com/@funuiyige/post/DDFFsb2hg3x",
    "https://www.threads.com/@genz.decades_c.dao/post/DSmru3wCQwr",
    "https://www.threads.com/@hck__464kenny/post/DSKqhVpAaQK",
    "https://www.threads.com/@hmtwinter/post/DKHQoKwikHF",
    "https://www.threads.com/@im1ey1ey/post/DS1slF5kyyO",
    "https://www.threads.com/@kka_m1i/post/DScpt0fEold",
    "https://www.threads.com/@ks_lam123/post/DTP3WRoj-rc",
    "https://www.threads.com/@lllokyinnn/post/DS6ln24k8eT",
    "https://www.threads.com/@louisary_/post/DTLTLTyiUfX",
    "https://www.threads.com/@naomi.lhl/post/DT5Yg-bkysQ",
    "https://www.threads.com/@neihofarnn/post/DSMJ-5wkb9P",
    "https://www.threads.com/@night_emo.everyday/post/DSK9vr4E_8F",
    "https://www.threads.com/@ninjatofuture/post/DTfs5ndE_na",
    "https://www.threads.com/@nlll_draw/post/DSM677ZkjKX",
    "https://www.threads.com/@redemptionstarts_/post/DSrQsz1gYYR",
    "https://www.threads.com/@southof_thesea/post/DSMcWJ-Emqr",
    "https://www.threads.com/@still_not_qualified/post/DSLAgBJDH5T",
    "https://www.threads.com/@suuuuuuumyi/post/DSMz3rNEl_2",
    "https://www.threads.com/@theworstelviswong/post/DSytPXhkj1h",
    "https://www.threads.com/@tszchingcos_junior/post/DS0LbXNEz37",
    "https://www.threads.com/@vincentlai87/post/DT18em3j36y",
    "https://www.threads.com/@why_not_both_yaaa/post/DSwQ488EfgZ",
    "https://www.threads.com/@wltle.__/post/DSzs-NSkwD7",
    "https://www.threads.com/@wong_wch/post/DSMYFk-iVr6",
    "https://www.threads.com/@wongst_711/post/DSKdgP-EuXb",
    "https://www.threads.com/@yingtungg__/post/DSKynuwCWFe",
    "https://www.threads.com/@yue7211._.cc/post/DTIFEdcFA-O",
    "https://www.threads.com/@yue7211._.cc/post/DUDiSGekt5P",
    "https://www.threads.com/@zwingyan/post/DSKxpAaE2Un",
]


def user_already_scraped(username: str) -> bool:
    return (OUTPUT_DIR / f"threads_{username}.json").exists()


def post_already_scraped(post_url: str) -> bool:
    m = re.search(r"/post/([A-Za-z0-9_-]+)", post_url)
    if not m:
        return False
    code = m.group(1)
    return (RAW_DIR / f"raw_post_{code}.json").exists()


def run(cmd: list[str]) -> int:
    print(f"\n>>> {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=ROOT)
    return result.returncode


def main():
    # ── Users ──────────────────────────────────────────────────────────────
    to_scrape_users = [u for u in ALL_USER_LINKS if not user_already_scraped(u)]
    skipped_users   = [u for u in ALL_USER_LINKS if user_already_scraped(u)]

    print(f"\n{'='*60}")
    print(f"USERS: {len(to_scrape_users)} to scrape, {len(skipped_users)} already scraped")
    if skipped_users:
        print(f"  Skipped: {', '.join(skipped_users)}")

    if to_scrape_users:
        # Split into batches of 10 to avoid overly long CLI
        BATCH = 10
        for i in range(0, len(to_scrape_users), BATCH):
            batch = to_scrape_users[i:i+BATCH]
            print(f"\n--- User batch {i//BATCH + 1}: {batch}")
            rc = run([sys.executable, "src/main.py", "--usernames"] + batch)
            if rc != 0:
                print(f"  [WARN] Batch exited with code {rc}")

    # ── Posts ──────────────────────────────────────────────────────────────
    to_scrape_posts = [u for u in ALL_POST_URLS if not post_already_scraped(u)]
    skipped_posts   = [u for u in ALL_POST_URLS if post_already_scraped(u)]

    print(f"\n{'='*60}")
    print(f"POSTS: {len(to_scrape_posts)} to scrape, {len(skipped_posts)} already scraped")
    if skipped_posts:
        for p in skipped_posts:
            print(f"  Skipped: {p}")

    for post_url in to_scrape_posts:
        m = re.search(r"/post/([A-Za-z0-9_-]+)", post_url)
        code = m.group(1) if m else post_url
        print(f"\n--- Post: {code}")
        rc = run([sys.executable, "src/main.py", "--post-url", post_url])
        if rc != 0:
            print(f"  [WARN] Post scrape exited with code {rc}")

    print(f"\n{'='*60}")
    print("Done.")


if __name__ == "__main__":
    main()
