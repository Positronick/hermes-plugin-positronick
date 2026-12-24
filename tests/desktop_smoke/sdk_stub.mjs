// A stand-in for @hermes/plugin-sdk: only what desktop/plugin.js imports. An import of anything this file lacks fails the load, as the
// real loader would. State lives on globalThis.__smoke (set by run.mjs).
const smoke = () => globalThis.__smoke

function component(name) {
  const fn = () => null
  fn.stubName = name
  return fn
}

export const Badge = component('Badge')
export const Button = component('Button')
export const EmptyState = component('EmptyState')
export const ErrorState = component('ErrorState')
export const Textarea = component('Textarea')
export const PALETTE_AREA = 'palette'
export const ROUTES_AREA = 'routes'
export const SIDEBAR_NAV_AREA = 'sidebar.nav'
export const host = {
  navigate: path => smoke().notes.push({ navigate: path }),
  notify: note => smoke().notes.push(note),
  state: { connectionId: { get: () => 'c1' }, profile: { get: () => 'default' } }
}
export const queryClient = { invalidateQueries: () => { smoke().invalidated += 1 } }
export const relativeTime = () => '2 hours ago'
export const useValue = atom => atom.get()
export function useQuery() {
  const s = smoke()
  if (s.loading) return { isLoading: true, isError: false, data: undefined, error: null }
  if (s.error) return { isLoading: false, isError: true, data: undefined, error: new Error(s.error) }
  return { isLoading: false, isError: false, data: s.data, error: null }
}
