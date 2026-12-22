#!/usr/bin/env node
import { readFile, rm, writeFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';

const PLUGIN_NAME = 'dsh-plugin-assistant';

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function usage() {
  return [
    '用法：node tools/uninstall.mjs [--home <DSH_HOME>] [--profile <名字>]',
    '',
    '从 DSH profile 卸载 dsh-plugin-assistant（只移除插件依赖、bundle 条目和 node_modules 目录）。',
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

  const profilePackage = await readJsonFile(packageJsonPath);
  let removedDependency = false;
  let removedBundle = false;

  if (isRecord(profilePackage.dependencies) && Object.hasOwn(profilePackage.dependencies, PLUGIN_NAME)) {
    delete profilePackage.dependencies[PLUGIN_NAME];
    removedDependency = true;
  }
  if (
    isRecord(profilePackage.dsh)
    && isRecord(profilePackage.dsh.profile)
    && Array.isArray(profilePackage.dsh.profile.bundles)
  ) {
    const before = profilePackage.dsh.profile.bundles.length;
    profilePackage.dsh.profile.bundles = profilePackage.dsh.profile.bundles.filter((item) => item !== PLUGIN_NAME);
    removedBundle = profilePackage.dsh.profile.bundles.length !== before;
  }
  await writeJsonFile(packageJsonPath, profilePackage);

  const targetDir = join(profileDir, 'node_modules', PLUGIN_NAME);
  const packageDirExisted = existsSync(targetDir);
  await rm(targetDir, { recursive: true, force: true });

  const errors = [];
  let parsedAfter;
  try {
    parsedAfter = await readJsonFile(packageJsonPath);
  } catch (error) {
    errors.push(`profile package.json 解析失败：${error.message}`);
  }
  if (parsedAfter) {
    if (isRecord(parsedAfter.dependencies) && Object.hasOwn(parsedAfter.dependencies, PLUGIN_NAME)) {
      errors.push(`dependencies 里仍然有 ${PLUGIN_NAME}`);
    }
    if (
      Array.isArray(parsedAfter?.dsh?.profile?.bundles)
      && parsedAfter.dsh.profile.bundles.includes(PLUGIN_NAME)
    ) {
      errors.push(`dsh.profile.bundles 里仍然有 ${PLUGIN_NAME}`);
    }
  }
  if (existsSync(targetDir)) errors.push(`node_modules 目录仍然存在：${targetDir}`);
  if (errors.length > 0) throw new Error(`卸载后校验失败：${errors.join('；')}`);

  console.log(JSON.stringify({
    ok: true,
    action: 'uninstall',
    home: options.home,
    profile: options.profile,
    removedDependency,
    removedBundle,
    removedPackageDir: packageDirExisted,
    note: '删除了一处 DSH 配置（package.json 的依赖和 bundles 条目）及 node_modules 里的插件目录；未改动 cordis.yml。请重启 DSH。',
  }, null, 2));
}

main().catch((error) => {
  const code = error && typeof error === 'object' ? error.code : '';
  const message = code === 'EPERM' || code === 'EACCES'
    ? `写入被拒绝（${error.path || '目标目录'}）。请用正常权限的桌面终端重新运行本脚本。`
    : (error && error.message ? error.message : String(error));
  console.error(`卸载失败：${message}`);
  process.exitCode = 1;
});