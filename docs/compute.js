import {$, api, node, select, status, table} from './ui/common.js';

async function loadView(view) {
  switch (view) {
    case 'dashboard': return (await import('./ui/workload.js')).mountWorkload;
    case 'chat': return (await import('./chat.js')).mountChat;
    case 'speech': return (await import('./audio.js')).mountSpeech;
    case 'tts': return (await import('./tts.js')).mountTTS;
    case 'models': return (await import('./ui/models.js')).mountModels;
    case 'model-overview': return (await import('./ui/overview.js')).mountOverview;
    case 'monitoring': return (await import('./ui/monitoring.js')).mountMonitoring;
    case 'terminal-log': return (await import('./ui/terminal-log.js')).mountTerminalLog;
    case 'access-log': return (await import('./ui/access-log.js')).mountAccessLog;
    case 'chat-requests': return (await import('./ui/chat-log.js')).mountChatLog;
    case 'connections':
    case 'tts-monitoring':
    case 'stt-monitoring': return (await import('./ui/service-monitor.js')).mountServiceMonitor;
    case 'stt-configuration': return (await import('./ui/whisper.js')).mountWhisper;
    case 'tts-configuration': return (await import('./ui/synthesis.js')).mountSynthesisConfiguration;
    case 'chat-configuration': return (await import('./configuration.js')).mountConfiguration;
    default: throw new Error('Unknown Compute page: ' + view);
  }
}

async function start() {
  const {view, prefix: root} = document.body.dataset;
  const navigation = $('site-nav');
  // Old bookmarks arrive at the home document because fragments never reach the server.
  if (location.pathname.endsWith('/') || location.pathname.endsWith('/index.html')) {
    function redirectBookmark() {
      const view = ['#configuration', '#model-routes'].includes(location.hash)
        ? 'chat-configuration' : location.hash.slice(1);
      const legacyPage = [...navigation.querySelectorAll('a[data-view]')]
        .find(link => link.dataset.view === view);
      if (!legacyPage) return false;
      const url = new URL(legacyPage.href);
      url.search = location.search;
      location.replace(url);
      return true;
    }
    if (redirectBookmark()) return;
    window.addEventListener('hashchange', redirectBookmark);
  }
  const menuGroups = [...navigation.querySelectorAll('[data-navigation-group]')];
  const pageChooser = $('site-page-chooser'), pageSelect = $('site-page-select');
  const compactNavigation = window.matchMedia('(max-width: 719px)');
  function closeMenus() {
    for (const menu of menuGroups) menu.open = false;
  }

  for (const menu of menuGroups) {
    const options = node('optgroup', undefined, {label: menu.querySelector('summary').textContent});
    for (const link of menu.querySelectorAll('a')) {
      options.append(node('option', link.textContent, {value: link.getAttribute('href')}));
    }
    pageSelect.append(options);
    menu.addEventListener('toggle', () => {
      if (menu.open) for (const other of menuGroups) if (other !== menu) other.open = false;
    });
  }
  pageChooser.addEventListener('submit', event => {
    event.preventDefault();
    location.assign(pageSelect.value);
  });
  pageChooser.hidden = false;
  navigation.setAttribute('data-chooser-ready', '');
  const currentLink = navigation.querySelector('[aria-current="page"]');
  pageSelect.value = currentLink.getAttribute('href');
  currentLink.closest('[data-navigation-group]')?.setAttribute('data-current', '');
  document.addEventListener('click', event => {
    if (!navigation.contains(event.target) || event.target.closest('a')) closeMenus();
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') for (const menu of menuGroups) if (menu.open) {
      menu.open = false; menu.querySelector('summary').focus(); event.preventDefault();
    }
  });
  $('skip-navigation').addEventListener('click', event => {
    event.preventDefault(); $('panel').focus();
  });
  if (view === 'index') {
    const base = new URL('.', location.href).href.replace(/\/$/, '');
    for (const address of document.querySelectorAll('[data-service-path]')) {
      address.textContent = base + address.dataset.servicePath;
    }
    return;
  }
  const contextDetails = $('context-details');
  if (contextDetails) {
    const sizeSidebar = () => { contextDetails.open = !compactNavigation.matches; };
    sizeSidebar();
    compactNavigation.addEventListener('change', sizeSidebar);
  }
  if (view === 'swagger') {
    const frame = $('swagger-frame');
    const closeOnFrameClick = () => frame.contentDocument?.addEventListener('click', closeMenus);
    frame.addEventListener('load', closeOnFrameClick);
    closeOnFrameClick();
    return;
  }
  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.isComposing || event.key !== 'Enter' || !(event.ctrlKey || event.metaKey)) return;
    const form = event.target.closest('form') || ($('context-panel')?.contains(event.target) ? $('panel').querySelector('form') : null);
    if (form && $('panel').contains(form) && !form.querySelector('button[type="submit"]:disabled')) {
      event.preventDefault(); form.requestSubmit();
    }
  });

  let mount, page, away = false, mounted = false;
  function activate(force = false) {
    if (away || !mount) return;
    if (!mounted) {
      page = mount({view, panel: $('panel'), sidebar: $('context-panel'), root, api, node, select, table});
      $('refresh').hidden = !page?.refresh;
      mounted = true;
    }
    if (!document.hidden) page?.refresh?.(force);
  }
  $('refresh').addEventListener('click', () => activate(true));
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) page?.pause?.();
    else activate();
  });
  window.addEventListener('pagehide', () => {
    away = true;
    page?.pause?.();
    if (page?.dispose) {
      page.dispose();
      $('panel').replaceChildren();
    }
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    away = false;
    if (page?.dispose) location.reload();
    else activate(true);
  });
  mount = await loadView(view);
  activate();
}

start().catch(error => status('Could not open this page. ' + error.message, 'error'));
