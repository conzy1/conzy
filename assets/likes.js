// Like count for every <div class="engage" data-day="trip/day-N"> on the page.
// Talks straight to Supabase's REST API. No libraries.

(() => {
  // ---- Fill these in from Supabase: Project Settings -> API. -------------------
  // The publishable/anon key is meant to be public; the database rules in
  // supabase/schema.sql are what keep things safe.
  const SUPABASE_URL = "";   // e.g. https://abcdefgh.supabase.co
  const SUPABASE_KEY = "";   // the "anon" / "publishable" key

  // Read aloud by screen readers only. Conzy writes this.
  const LIKE_LABEL = "[PLACEHOLDER: like button label (screen readers)]";
  // ---------------------------------------------------------------------------

  const ready = SUPABASE_URL && SUPABASE_KEY;
  const api = (path, opts = {}) =>
    fetch(`${SUPABASE_URL}/rest/v1/${path}`, {
      ...opts,
      headers: { apikey: SUPABASE_KEY, "Content-Type": "application/json", ...(opts.headers || {}) },
    }).then(r => { if (!r.ok) throw new Error(r.status); return r.status === 201 || r.status === 204 ? null : r.json(); });

  const likedKey = day => `liked:${day}`;

  function build(box) {
    const day = box.dataset.day;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "like";
    btn.setAttribute("aria-label", LIKE_LABEL);
    const heart = document.createElement("span");
    heart.className = "heart"; heart.textContent = "♥"; heart.setAttribute("aria-hidden", "true");
    const count = document.createElement("span");
    count.className = "count"; count.textContent = "0";
    btn.append(heart, count);

    const setLiked = on => { btn.classList.toggle("liked", on); btn.setAttribute("aria-pressed", String(on)); };
    setLiked(!!localStorage.getItem(likedKey(day)));

    btn.onclick = async () => {
      if (btn.classList.contains("liked")) return;          // one like per browser
      setLiked(true);
      count.textContent = String(+count.textContent + 1);
      localStorage.setItem(likedKey(day), "1");
      if (!ready) return;
      try { await api("likes", { method: "POST", body: JSON.stringify({ day_id: day }), headers: { Prefer: "return=minimal" } }); }
      catch { setLiked(false); count.textContent = String(+count.textContent - 1); localStorage.removeItem(likedKey(day)); }
    };

    box.append(btn);
    return { day, count };
  }

  async function init() {
    const boxes = [...document.querySelectorAll(".engage[data-day]")].map(build);
    if (!boxes.length) return;
    if (!ready) { console.warn("likes.js: add SUPABASE_URL and SUPABASE_KEY to turn on likes."); return; }
    const ids = boxes.map(b => `"${b.day}"`).join(",");
    try {
      const counts = await api(`like_counts?select=day_id,likes&day_id=in.(${ids})`);
      for (const b of boxes) {
        const c = counts.find(x => x.day_id === b.day);
        if (c) b.count.textContent = String(c.likes);
      }
    } catch (e) { console.warn("likes.js: could not load counts", e); }
  }

  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", init) : init();
})();
