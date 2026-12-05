import i18n from "i18next";
import { initReactI18next } from "react-i18next";

const en = {
  title: "TIDELINE Control Tower",
  fleet: "Fleet Map",
  chaos: "Chaos Console",
  tenants: "Tenants",
  timeMachine: "Sanctions Time Machine",
  finops: "FinOps & Proof",
  mode: "Mode",
  vessel: "Vessel",
  findings: "Open Findings",
  severity: "Max Severity",
  flag: "Flag",
  runScenario: "Run Scenario",
  status: "Status",
  receipt: "Proof Receipt",
  enforcement: "Enforcement",
  violations: "Violations",
  receipts: "Proof Receipts",
  noData: "No data available",
  loading: "Loading...",
  mapError: "Map could not be loaded. Alert data is shown below.",
  attribution: "Attribution",
};

const ar: Record<string, string> = {
  title: "برج المراقبة TIDELINE",
  fleet: "خريطة الأسطول",
  chaos: "وحدة التحكم بالفوضى",
  tenants: "المستأجرون",
  timeMachine: "آلة الزمن للعقوبات",
  finops: "العمليات المالية والإثبات",
  mode: "الوضع",
  vessel: "السفينة",
  findings: "النتائج المفتوحة",
  severity: "أقصى خطورة",
  flag: "العلم",
  runScenario: "تشغيل السيناريو",
  status: "الحالة",
  receipt: "إيصال الإثبات",
  enforcement: "التنفيذ",
  violations: "المخالفات",
  receipts: "إيصالات الإثبات",
  noData: "لا توجد بيانات متاحة",
  loading: "جاري التحميل...",
  mapError: "تعذر تحميل الخريطة. يتم عرض بيانات التنبيه أدناه.",
  attribution: "الإسناد",
};

void i18n.use(initReactI18next).init({
  resources: { en: { translation: en }, ar: { translation: ar } },
  lng: document.documentElement.lang === "ar" ? "ar" : "en",
  fallbackLng: "en",
  interpolation: { escapeValue: false },
});

export default i18n;
