#!/usr/bin/env node
import { copyFile, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const PLUGIN_NAME = 'dsh-plugin-assistant';
const scriptDir = dirname(fileURLToPath(import.meta.url));
const pluginRoot = resolve(scriptDir, '..');

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function usage() {
  return [
    '用法：node tools/install.mjs [--home <DSH_HOME>] [--profile <名字>]',
    '',
    '把 dsh-plugin-assistant 安装到 DSH profile。',
    '  --home     DSH home 目录，默认 %USERPROFILE%\\.dsh',
    '  --profile  profile 名称，默认 web',
    '  --help     显示本帮助',
  ].join('\n');
}

function parseArgs(argv) {
  const defaultHome = process.env.USERPROFILE
    ? join(process.env.USERPROFILE, '.dsh')
    : join(homedir(), '.dsh');
  let home = defaultHome;
  let profile = 'web';
  let help = false;

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--help' || arg === '-h') {
      help = true;
      continue;
    }
    if (arg === '--home' || arg === '--profile') {
      const value = argv[i + 1];
      if (!value || value.startsWith('--')) throw new Error(`${arg} 后面缺少参数值。`);
      i += 1;
      if (arg === '--home') home = value;
      else profile = value;
      continue;
    }
    if (arg.startsWith('--home=')) {
      const value = arg.slice('--home='.length);
      if (!value) throw new Error('--home 不能为空。');
      home = value;
      continue;
    }
    if (arg.startsWith('--profile=')) {
      const value = arg.slice('--profile='.length);
      if (!value) throw new Error('--profile 不能为空。');
      profile = value;
      continue;
    }
    throw new Error(`不认识的参数：${arg}`);
  }

  if (profile === '' || profile.includes('/') || profile.includes('\\') || profile === '.' || profile === '..') {
    throw new Error(`profile 名称不合法：${profile}`);
  }
  return { home: resolve(home), profile, help };
}

function stripBom(text) {
  return text.charCodeAt(0) === 0xFEFF ? text.slice(1) : text;
}

async function readJsonFile(filePath) {
  const text = await readFile(filePath, 'utf8');
  return JSON.parse(stripBom(text));
}

async function writeJsonFile(filePath, value) {
  await writeFile(filePath, `${JSON.stringify(value, null, 2)}\n`, 'utf8');
}

function makeTimestamp() {
  return new Date().toISOString().replace(/[:.]/g, '-');
}

async function verifyInstall(profileDir, packageJsonPath, targetDir) {
  const errors = [];
  let profilePackage;
  try {
    profilePackage = await readJsonFile(packageJsonPath);
  } catch (error) {
    errors.push(`profile package.json 解析失败：${error.message}`);
    return { ok: false, errors };
  }

  const dependency = isRecord(profilePackage.dependencies)
    ? profilePackage.dependencies[PLUGIN_NAME]
    : undefined;
  if (typeof dependency !== 'string' || !dependency.trim()) {
    errors.push(`profile package.json 的 dependencies 缺少 ${PLUGIN_NAME}`);
  }

  const bundles = profilePackage?.dsh?.profile?.bundles;
  if (!Array.isArray(bundles) || !bundles.includes(PLUGIN_NAME)) {
    errors.push(`profile package.json 的 dsh.profile.bundles 缺少 ${PLUGIN_NAME}`);
  }

  const targetPackagePath = join(targetDir, 'package.json');
  if (!existsSync(targetPackagePath)) {
    errors.push(`缺少 ${targetPackagePath}`);
  } else {
    try {
      const targetPackage = await readJsonFile(targetPackagePath);
      if (targetPackage.name !== PLUGIN_NAME) {
        errors.push(`${targetPackagePath} 的 name 不是 ${PLUGIN_NAME}`);
      }
    } catch (error) {
      errors.push(`${targetPackagePath} 解析失败：${error.message}`);
    }
  }

  const targetIndex = join(targetDir, 'lib', 'index.js');
  if (!existsSync(targetIndex)) errors.push(`缺少 ${targetIndex}`);
  const targetPatch = join(targetDir, 'cordis.patch.yml');
  if (!existsSync(targetPatch)) errors.push(`缺少 ${targetPatch}`);

  return { ok: errors.length === 0, errors, profileDir, dependency, bundles };
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (options.help) {
    console.log(usage());
    return;
  }

  const profileDir = join(options.home, 'profiles', options.profile);
  const packageJsonPath = join(profileDir, 'package.json');
  if (!existsSync(profileDir)) throw new Error(`找不到 profile 目录：${profileDir}`);
  if (!existsSync(packageJsonPath)) throw new Error(`找不到 profile 配置：${packageJsonPath}`);

  const sourcePackageJson = join(pluginRoot, 'package.json');
  const sourcePatch = join(pluginRoot, 'cordis.patch.yml');
  const sourceIndex = join(pluginRoot, 'lib', 'index.js');
  for (const required of [sourcePackageJson, sourcePatch, sourceIndex]) {
    if (!existsSync(required)) throw new Error(`插件源文件缺失：${required}`);
  }

  const backupDir = join(pluginRoot, '.dsh-dev', `backup-profile-${makeTimestamp()}`);
  await mkdir(backupDir, { recursive: true });
  await copyFile(packageJsonPath, join(backupDir, 'package.json'));
  const profilePatchPath = join(profileDir, 'cordis.patch.yml');
  if (existsSync(profilePatchPath)) {
    await copyFile(profilePatchPath, join(backupDir, 'cordis.patch.yml'));
  }

  const targetDir = join(profileDir, 'node_modules', PLUGIN_NAME);
  await rm(targetDir, { recursive: true, force: true });
  await mkdir(join(targetDir, 'lib'), { recursive: true });
  await copyFile(sourcePackageJson, join(targetDir, 'package.json'));
  await copyFile(sourcePatch, join(targetDir, 'cordis.patch.yml'));
  await copyFile(sourceIndex, join(targetDir, 'lib', 'index.js'));
  const readmePath = join(pluginRoot, 'README.md');
  if (existsSync(readmePath)) {
    await copyFile(readmePath, join(targetDir, 'README.md'));
  }

  const profilePackage = await readJsonFile(packageJsonPath);
  if (!isRecord(profilePackage.dependencies)) profilePackage.dependencies = {};
  profilePackage.dependencies[PLUGIN_NAME] = `file:${pluginRoot}`;

  if (!isRecord(profilePackage.dsh)) profilePackage.dsh = {};
  if (!isRecord(profilePackage.dsh.profile)) profilePackage.dsh.profile = {};
  if (!Array.isArray(profilePackage.dsh.profile.bundles)) profilePackage.dsh.profile.bundles = [];
  if (!profilePackage.dsh.profile.bundles.includes(PLUGIN_NAME)) {
    profilePackage.dsh.profile.bundles.push(PLUGIN_NAME);
  }
  await writeJsonFile(packageJsonPath, profilePackage);

  const verification = await verifyInstall(profileDir, packageJsonPath, targetDir);
  if (!verification.ok) {
    throw new Error(`安装后校验失败：${verification.errors.join('；')}`);
  }

  console.log(JSON.stringify({
    ok: true,
    action: 'install',
    home: options.home,
    profile: options.profile,
    pluginDir: targetDir,
    dependency: profilePackage.dependencies[PLUGIN_NAME],
    bundle: PLUGIN_NAME,
    backupDir,
    note: '插件零第三方依赖，已直接复制到 profile 的 node_modules；无需联网安装。请重启 DSH 使工具生效。',
  }, null, 2));
}

main().catch((error) => {
  const code = error && typeof error === 'object' ? error.code : '';
  const message = code === 'EPERM' || code === 'EACCES'
    ? `写入被拒绝（${error.path || '目标目录'}）。请用正常权限的桌面终端重新运行本脚本。`
    : (error && error.message ? error.message : String(error));
  console.error(`安装失败：${message}`);
  process.exitCode = 1;
});