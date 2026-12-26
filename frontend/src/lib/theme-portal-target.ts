/** Popovers must stay under the element that carries the theme class, or `dark:` styles do not apply to them. */
export function themePortalTarget(): HTMLElement {
  return document.querySelector<HTMLElement>('body [data-dr-theme]') ?? document.body
}
