export function formatPostText(post) {
  const description = post?.description?.trim();
  const hashtags = post?.hashtags?.trim().replace(/\s+/g, ' ');
  return [description, hashtags].filter(Boolean).join('\n');
}

export function parsePostText(text) {
  const lines = text.trim().split(/\r?\n/);
  const lastLine = lines.at(-1).trim();
  const hashtags = /^(?:#[^\s#]+)(?:[ \t]+#[^\s#]+)*$/.test(lastLine) ? lines.pop().trim() : '';
  return {description: lines.join('\n').trim(), hashtags};
}
