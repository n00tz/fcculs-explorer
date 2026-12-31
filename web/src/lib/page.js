// SvelteKit 3 removed $app/stores. These components use legacy `$:` reactivity,
// which does not track $app/state directly, so expose it as a store.
import { page as state } from '$app/state';
import { toStore } from 'svelte/store';

export const page = toStore(() => ({ params: state.params, url: state.url }));
