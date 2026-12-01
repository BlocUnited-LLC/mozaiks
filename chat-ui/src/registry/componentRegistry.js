/**
 * Component Registry
 *
 * Central registry for mapping component names from backend-composed navigation to React components.
 * Platform and workflow UI packages can register additional components at runtime.
 *
 * @module @mozaiks/chat-ui/registry
 */

const registry = new Map();

/**
 * Register a component in the registry
 * @param {string} name - Component name used in backend-composed navigation
 * @param {React.ComponentType} component - React component
 * @param {Object} options - Optional metadata
 * @param {boolean} options.core - Whether this is a core component
 * @param {string} options.description - Component description
 */
export function registerComponent(name, component, options = {}) {
  const existing = registry.get(name);
  const now = Date.now();

  if (existing && !options.override) {
    if (existing.component === component) {
      registry.set(name, {
        ...existing,
        core: options.core ?? existing.core,
        description: options.description || existing.description || '',
        lastRegisteredAt: now,
        duplicateRegistrations: (existing.duplicateRegistrations || 0) + 1,
      });
      return;
    }

    console.warn(`⚠️ [ComponentRegistry] Component "${name}" already registered. Use override: true to replace.`);
    return;
  }

  registry.set(name, {
    component,
    core: options.core || false,
    description: options.description || '',
    registeredAt: now,
    duplicateRegistrations: 0
  });

  if (process.env.NODE_ENV === 'development') {
  }
}

/**
 * Get a component from the registry
 * @param {string} name - Component name
 * @returns {React.ComponentType|null} The component or null if not found
 */
export function getComponent(name) {
  const entry = registry.get(name);
  return entry?.component || null;
}

/**
 * Check if a component is registered
 * @param {string} name - Component name
 * @returns {boolean}
 */
export function hasComponent(name) {
  return registry.has(name);
}

export default {
  registerComponent,
  getComponent,
  hasComponent,
};
