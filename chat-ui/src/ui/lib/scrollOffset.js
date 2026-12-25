// Hosts with a fixed or sticky header set --mozaiks-scroll-offset once (for
// example `:root { --mozaiks-scroll-offset: 72px }`). Result containers use it
// as scroll-margin-top so a result scrolled into view lands below the header.
export const SCROLL_OFFSET_STYLE = Object.freeze({ scrollMarginTop: 'var(--mozaiks-scroll-offset, 0px)' });
