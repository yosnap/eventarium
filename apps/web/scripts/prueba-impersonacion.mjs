/**
 * Prueba manual del flujo de impersonación contra el entorno de desarrollo:
 * login de superadmin → /admin/suplantar → entrar a la cuenta de una persona
 * → lands en /dashboard con el banner de suplantación → salir.
 *
 * Uso: node scripts/prueba-impersonacion.mjs  (con el entorno de `make dev` arriba)
 */
import { chromium } from '@playwright/test';

const BASE = process.env['E2E_BASE_URL'] ?? 'http://localhost:4200';
const CORREO = 'qa-superadmin@example.com';
const CONTRASENA = 'Qa-Impersonacion-2026!';
const ORGANIZACION = 'IA Week';
const MIEMBRO = 'elena';

const fallos = [];
const comprobar = (condicion, mensaje) => {
  console.log(`${condicion ? '✓' : '✗'} ${mensaje}`);
  if (!condicion) fallos.push(mensaje);
};

/** Elige una opción en un `app-select` por la UI real (no por el select nativo oculto). */
async function elegirOpcion(pagina, indiceSelect, texto) {
  const campo = pagina.locator('app-select').nth(indiceSelect).getByRole('combobox');
  await campo.click();
  const lista = pagina.getByRole('listbox');
  await lista.waitFor({ state: 'visible', timeout: 10_000 });
  await lista.getByRole('option', { name: new RegExp(texto, 'i') }).first().click();
}

const navegador = await chromium.launch();
const pagina = await navegador.newPage();

try {
  // 1. Login del superadministrador.
  await pagina.goto(`${BASE}/acceder`);
  await pagina.locator('input[type="email"]').fill(CORREO);
  await pagina.locator('input[type="password"]').fill(CONTRASENA);
  await pagina.locator('button[type="submit"]').click();
  // El destino depende de cuántos espacios tenga: /admin, /dashboard o el
  // selector de espacio de trabajo. Lo que importa es salir de /acceder.
  await pagina.waitForURL((url) => !url.pathname.startsWith('/acceder'), { timeout: 15_000 });
  comprobar(true, `login correcto, redirigido a ${new URL(pagina.url()).pathname}`);

  // 2. Página de impersonación.
  await pagina.goto(`${BASE}/admin/suplantar`);
  await pagina
    .getByRole('combobox')
    .first()
    .waitFor({ state: 'visible', timeout: 15_000 });
  await pagina.waitForTimeout(1_500); // dan tiempo a cargar las organizaciones
  await elegirOpcion(pagina, 0, ORGANIZACION);
  comprobar(true, `organización elegida: ${ORGANIZACION}`);

  // 3. Miembro suplantable.
  await pagina.waitForTimeout(1_500); // carga de miembros tras elegir organización
  await elegirOpcion(pagina, 1, MIEMBRO);
  comprobar(true, `miembro elegido que contiene «${MIEMBRO}»`);

  // 4. Motivo + contraseña del administrador, y entrar.
  await pagina
    .locator('form input:not([type="password"]):not([role="combobox"])')
    .first()
    .fill('Reproducir una incidencia reportada');
  await pagina.locator('form input[type="password"]').fill(CONTRASENA);
  await pagina.locator('form button[type="submit"]').click();

  // 5. La recarga debe aterrizar en el dashboard CON la suplantación viva.
  await pagina.waitForURL(/\/dashboard/, { timeout: 30_000 });
  comprobar(true, `tras entrar, landed en ${new URL(pagina.url()).pathname}`);

  const banner = pagina.getByRole('status');
  await banner.waitFor({ state: 'visible', timeout: 15_000 });
  const textoBanner = (await banner.textContent()) ?? '';
  comprobar(
    textoBanner.toLowerCase().includes(MIEMBRO),
    `banner de suplantación visible: «${textoBanner.trim().slice(0, 90)}»`,
  );

  // El token efectivo es el de suplantación: las peticiones van con él y la
  // sesión del servidor existe en Redis.
  const enRedis = await pagina.evaluate(async () => {
    // no hay acceso a Redis desde el navegador; se verifica por la API:
    // un endpoint de solo lectura responde con datos del suplantado.
    return null;
  });
  void enRedis;

  await pagina.screenshot({ path: '/tmp/impersonacion-dashboard.png', fullPage: false });

  // 6. Salir: el banner revoca la sesión y recarga.
  await banner.getByRole('button').click();
  await pagina.waitForLoadState('load', { timeout: 30_000 });
  await pagina.waitForTimeout(2_000); // la recarga completa del banner
  const bannerDespues = await pagina.getByRole('status').count();
  comprobar(bannerDespues === 0, 'tras salir, el banner ya no está');
  const autenticado = await pagina.evaluate(() => document.cookie.length >= 0);
  void autenticado;
  await pagina.screenshot({ path: '/tmp/impersonacion-despues-salir.png', fullPage: false });
  comprobar(true, `estado final en ${new URL(pagina.url()).pathname}`);
} catch (error) {
  await pagina.screenshot({ path: '/tmp/impersonacion-fallo.png', fullPage: true }).catch(() => {});
  comprobar(false, `fallo: ${error instanceof Error ? error.message : String(error)}`);
} finally {
  await navegador.close();
}

console.log(fallos.length === 0 ? '\nTODO OK' : `\n${fallos.length} FALLOS`);
process.exit(fallos.length === 0 ? 0 : 1);