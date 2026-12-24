import { computed, signal, type Signal } from '@preact/signals';
import type { CinemaItem, SearchMeta } from '../pages/cinema/types';

export type CinemaSection = 'today' | 'library' | 'discover' | 'following';

export interface CinemaDestination {
  section: CinemaSection;
  item?: CinemaItem;
  search?: boolean;
}

interface Filters {
  categoryFilter: 'all' | 'movie' | 'tv' | 'variety';
  localFilter: string;
  sortBy: 'default' | 'year' | 'title';
  followingView: 'series' | 'calendar';
}

export interface CinemaSearchResults {
  keyword: string;
  items: CinemaItem[] | null;
  meta: SearchMeta | null;
  message: string;
}

interface CinemaVisit extends CinemaDestination {
  filters: Signal<Filters>;
  scrollY?: number;
  sheetScroll?: number;
  focus?: string;
  results?: CinemaSearchResults;
}

function newVisit(destination: CinemaDestination, filters = signal<Filters>({
  categoryFilter: 'all', localFilter: '', sortBy: 'default', followingView: 'series',
})): CinemaVisit {
  return { ...destination, filters };
}

// Only the router's index and canonical hash go into browser history.
const visits = new Map<number, CinemaVisit>();
export const cinemaVisit = signal(newVisit({ section: 'today' }));
export const cinemaSection = computed(() => cinemaVisit.value.section);

export function updateCinemaFilters(next: Partial<Filters>) {
  const { filters } = cinemaVisit.peek();
  filters.value = { ...filters.peek(), ...next };
}

export function leaveCinema(index: number) {
  const visit = cinemaVisit.peek();
  visit.scrollY = window.scrollY;
  if (visit.search) visit.sheetScroll = document.getElementById('cinemaSearchSheet')?.scrollTop;
  visits.delete(index);
  visits.set(index, visit);
  if (visits.size > 50) visits.delete(visits.keys().next().value!);
}

export function enterCinema(index: number, hash: string, restore: boolean, requested?: CinemaDestination) {
  const alias = hash.replace(/^#/, '').split('/')[0];
  const section = alias === 'library' || alias === 'discover' || alias === 'following' ? alias : 'today';
  const saved = restore && alias === 'cinema' ? visits.get(index) : undefined;
  if (!restore) {
    for (const key of visits.keys()) if (key >= index) visits.delete(key);
  }
  const filters = requested?.item || requested?.search ? cinemaVisit.peek().filters : undefined;
  cinemaVisit.value = saved ?? newVisit(requested ?? { section }, filters);
}

export function resetCinemaHistory(section: CinemaSection = 'today') {
  visits.clear();
  cinemaVisit.value = newVisit({ section });
}
