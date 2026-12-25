"""Notification rows of the new X layout."""

# One row of the modern layout, or null when its shape is not a known one.
# Only a recommendation is known to preview the post that its row links to.
_MODERN_ROW = r"""item => {
  const articles=[...item.querySelectorAll('article')].filter(node=>!node.parentElement.closest('article'));
  if (articles.length!==1) return null;
  const card=articles[0];
  const picture=img=>({type:'image',url:img.currentSrc || img.src,alt_text:img.alt.slice(0,1000) || null});
  if (card.querySelector('[data-post-avatar]')) {
    if (!(ELIGIBLE_CARD)(card)) return null;
    const post=(MODERN_SNAPSHOT)(card);
    if (!post.status_url || !post.handle) return null;
    const handle=post.handle.slice(1);
    const stamp=card.querySelector('a[id$="-time"]');
    return {row_kind:'post',text:card.innerText.trim().slice(0,12000),action_copy:null,
      actors:[{href:'/'+handle,avatar_handle:handle,name:post.name}],created_at:post.created_at,
      timestamp_text:stamp ? stamp.innerText.trim().slice(0,200) : null,post_text:post.text.slice(0,10000),
      post_links:[post.status_url],media:post.media.slice(0,5),post_context_partial:false};
  }
  const link=item.querySelector('[role="link"][data-href]');
  if (!item.dataset.key.startsWith('notification-') || !link || !link.contains(card)) return null;
  const inText=node=>node.closest('div[dir="auto"]');
  const faces=[...card.querySelectorAll('a[href] img[alt^="@"]')].filter(img=>!inText(img)).slice(0,20);
  const title=document.getElementById((card.getAttribute('aria-labelledby') || '').split(' ')[0]);
  const recommended=!!card.querySelector('svg[data-icon="icon-notifications-recommendation-color"]');
  const stamps=title && card.contains(title) ? [...title.parentElement.querySelectorAll('span[dir="auto"][id]')].filter(node=>node!==title) : [];
  const texts=[...card.querySelectorAll('div[dir="auto"][lang]')];
  const status=/^\/[A-Za-z0-9_]{1,15}\/status\/[0-9]+$/.test(link.dataset.href) ? link.dataset.href : null;
  return {row_kind:'notification',text:card.innerText.trim().slice(0,12000),action_copy:null,
    actors:faces.map(img=>({href:img.closest('a').getAttribute('href'),avatar_handle:img.alt.slice(1),
      name:recommended && faces.length===1 && title ? title.innerText.trim().slice(0,200) || null : null})),
    created_at:null,timestamp_text:stamps.length===1 ? stamps[0].innerText.trim().slice(0,200) : null,
    post_text:texts.length===1 ? texts[0].innerText.slice(0,10000) : null,post_links:status ? [status] : [],
    media:[...card.querySelectorAll('img')].filter(img=>!img.closest('a') && /^https:\/\/pbs\.twimg\.com\/media\//.test(img.src)).slice(0,4).map(picture),
    preview_is_linked:recommended,post_context_partial:true};
}"""
