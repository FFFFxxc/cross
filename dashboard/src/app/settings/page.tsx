import { AppShell } from "@/components/app-shell";
import { SettingsLoader } from "@/components/settings-loader";
import { AiSettingsLoader } from "@/components/ai-settings-loader";

export default function SettingsPage() {
  return (
    <AppShell>
      <div className="page-heading"><div><p className="eyebrow">Автоматика</p><h1>Настройки</h1></div></div>
      <p className="notice">Пороги действуют при автопубликации. Сортировка меняет только порядок карточек на экране.</p>
      <SettingsLoader />
      <AiSettingsLoader />
    </AppShell>
  );
}
