/**
 * Enterprise Python ML Code AST / Token Parser Utility.
 * Extracts pipeline configuration (target column, feature columns, algorithm,
 * scaler, imputer, train/test split, random seed) from Python scripts.
 */

export interface ParsedHyperparameters {
  n_estimators?: number;
  max_depth?: number | null;
  learning_rate?: number;
  C?: number;
  penalty?: string;
  criterion?: string;
  [key: string]: string | number | boolean | null | undefined;
}

export interface ParsedPipelineConfig {
  target?: string;
  features?: string[];
  algorithm?: string;
  scaler?: string;
  imputer?: string;
  testSplit?: number;
  seed?: number;
  cvFolds?: number;
  hyperparameters?: ParsedHyperparameters;
  isSynced: boolean;
  parseError?: string;
}

function stripPythonComments(src: string): string {
  return src
    .split('\n')
    .map((line) => {
      let inSingle = false;
      let inDouble = false;
      for (let i = 0; i < line.length; i++) {
        const ch = line[i];
        if (ch === '\\' && i + 1 < line.length) {
          i++;
          continue;
        }
        if (ch === "'" && !inDouble) inSingle = !inSingle;
        else if (ch === '"' && !inSingle) inDouble = !inDouble;
        else if (ch === '#' && !inSingle && !inDouble) return line.slice(0, i);
      }
      return line;
    })
    .join('\n');
}

export function parsePipelineTargetAndConfig(code: string): ParsedPipelineConfig {
  const result: ParsedPipelineConfig = { isSynced: false, hyperparameters: {} };
  if (!code || typeof code !== 'string') {
    result.parseError = 'Empty code buffer';
    return result;
  }

  const scanCode = stripPythonComments(code);

  // 1. Target column extraction
  // Patterns:
  //   target_col = "churn" / target_column = "churn"
  //   TARGET_COLUMN = "churn" / TARGET = "churn" / target = "churn"
  //   y = df["churn"] / y = data["churn"]
  //   target_column="churn"
  const targetMatch1 = scanCode.match(/(?:target_col(?:umn)?|TARGET_COLUMN|TARGET|target)\s*=\s*['"]([^'"]+)['"]/);
  if (targetMatch1 && targetMatch1[1]?.trim()) {
    result.target = targetMatch1[1].trim();
  } else {
    const targetMatch2 = scanCode.match(/\by\s*=\s*(?:df|data)\[['"]([^'"]+)['"]\]/);
    if (targetMatch2 && targetMatch2[1]?.trim()) {
      result.target = targetMatch2[1].trim();
    } else {
      const targetMatch3 = scanCode.match(/target_column\s*=\s*['"]([^'"]+)['"]/);
      if (targetMatch3 && targetMatch3[1]?.trim()) {
        result.target = targetMatch3[1].trim();
      }
    }
  }

  // 2. Feature columns extraction
  // Pattern: feature_cols = [...] or feature_columns = [...]
  const featMatch = scanCode.match(/(?:feature_cols|feature_columns)\s*=\s*\[([\s\S]*?)\]/);
  if (featMatch && featMatch[1]) {
    const items = featMatch[1].match(/['"]([^'"]+)['"]/g);
    if (items && items.length > 0) {
      result.features = items.map((s) => s.replace(/['"]/g, '').trim()).filter(Boolean);
    }
  }

  // 3. Algorithm extraction matching canonical backend ALGORITHM_REGISTRY keys
  if (/\bRandomForestClassifier\b/.test(scanCode)) result.algorithm = 'random_forest_classifier';
  else if (/\bRandomForestRegressor\b/.test(scanCode)) result.algorithm = 'random_forest_regressor';
  else if (/\bGradientBoostingClassifier\b/.test(scanCode)) result.algorithm = 'gradient_boosting_classifier';
  else if (/\bGradientBoostingRegressor\b/.test(scanCode)) result.algorithm = 'gradient_boosting_regressor';
  else if (/\bXGBClassifier\b/.test(scanCode)) result.algorithm = 'xgboost_classifier';
  else if (/\bXGBRegressor\b/.test(scanCode)) result.algorithm = 'xgboost_regressor';
  else if (/\bLGBMClassifier\b/.test(scanCode)) result.algorithm = 'lightgbm_classifier';
  else if (/\bLGBMRegressor\b/.test(scanCode)) result.algorithm = 'lightgbm_regressor';
  else if (/\bDecisionTreeClassifier\b/.test(scanCode)) result.algorithm = 'decision_tree_classifier';
  else if (/\bDecisionTreeRegressor\b/.test(scanCode)) result.algorithm = 'decision_tree_regressor';
  else if (/\bLogisticRegression\b/.test(scanCode)) result.algorithm = 'logistic_regression';
  else if (/\bLinearRegression\b/.test(scanCode)) result.algorithm = 'linear_regression';
  else if (/\bRidgeClassifier\b/.test(scanCode)) result.algorithm = 'ridge_classifier';
  else if (/\bRidge\b/.test(scanCode)) result.algorithm = 'ridge_regression';
  else if (/\bLasso\b/.test(scanCode)) result.algorithm = 'lasso_regression';
  else if (/\bGaussianNB\b/.test(scanCode)) result.algorithm = 'gaussian_nb';
  else if (/\bSVC\b/.test(scanCode)) result.algorithm = 'support_vector_classifier';
  else if (/\bSVR\b/.test(scanCode)) result.algorithm = 'svr';
  else if (/\bKNeighborsClassifier\b/.test(scanCode)) result.algorithm = 'k_nearest_neighbors_classifier';
  else if (/\bKNeighborsRegressor\b/.test(scanCode)) result.algorithm = 'k_nearest_neighbors_regressor';

  // 4. Scaler extraction
  if (/\bStandardScaler\b/.test(scanCode)) result.scaler = 'standard_scaler';
  else if (/\bMinMaxScaler\b/.test(scanCode)) result.scaler = 'min_max_scaler';
  else if (/\bRobustScaler\b/.test(scanCode)) result.scaler = 'robust_scaler';
  else if (/\bMaxAbsScaler\b/.test(scanCode)) result.scaler = 'max_abs_scaler';
  else if (/\bNormalizer\b/.test(scanCode)) result.scaler = 'normalizer';

  // 5. Imputer extraction
  if (/\bKNNImputer\b/.test(scanCode)) {
    result.imputer = 'knn';
  } else {
    const impMatch = scanCode.match(/SimpleImputer\s*\([^)]*strategy\s*=\s*['"]([^'"]+)['"]/i);
    if (impMatch && impMatch[1]) {
      result.imputer = impMatch[1].toLowerCase().trim();
    }
  }

  // 6. Split extraction (test_size = 0.2 => train = 0.8)
  const splitMatch = scanCode.match(/test_size\s*=\s*([0-9.]+)/i);
  if (splitMatch && splitMatch[1]) {
    const val = parseFloat(splitMatch[1]);
    if (!isNaN(val) && val > 0 && val < 1) {
      result.testSplit = Math.round((1 - val) * 100) / 100;
    }
  }

  // 7. Random seed extraction
  const seedMatch = scanCode.match(/random_state\s*=\s*([0-9]+)/i);
  if (seedMatch && seedMatch[1]) {
    const s = parseInt(seedMatch[1], 10);
    if (!isNaN(s)) result.seed = s;
  }

  // 8. Cross-validation folds extraction
  const cvMatch = scanCode.match(/(?:cv|cv_folds|n_splits)\s*=\s*([0-9]+)/i);
  if (cvMatch && cvMatch[1]) {
    const cv = parseInt(cvMatch[1], 10);
    if (!isNaN(cv) && cv >= 2) result.cvFolds = cv;
  }

  // 9. Hyperparameters extraction
  const hyp: ParsedHyperparameters = {};
  const nEstMatch = scanCode.match(/n_estimators\s*=\s*([0-9]+)/i);
  if (nEstMatch) hyp.n_estimators = parseInt(nEstMatch[1], 10);

  const maxDepthMatch = scanCode.match(/max_depth\s*=\s*([0-9]+|None)/i);
  if (maxDepthMatch) {
    hyp.max_depth = maxDepthMatch[1].toLowerCase() === 'none' ? null : parseInt(maxDepthMatch[1], 10);
  }

  const lrMatch = scanCode.match(/learning_rate\s*=\s*([0-9.]+)/i);
  if (lrMatch) hyp.learning_rate = parseFloat(lrMatch[1]);

  const cMatch = scanCode.match(/\bC\s*=\s*([0-9.]+)/);
  if (cMatch) hyp.C = parseFloat(cMatch[1]);

  const penaltyMatch = scanCode.match(/penalty\s*=\s*['"]([^'"]+)['"]/i);
  if (penaltyMatch) hyp.penalty = penaltyMatch[1];

  const criterionMatch = scanCode.match(/criterion\s*=\s*['"]([^'"]+)['"]/i);
  if (criterionMatch) hyp.criterion = criterionMatch[1];

  result.hyperparameters = hyp;

  if (result.target) {
    result.isSynced = true;
  } else {
    result.parseError = 'No documented target column assignment detected (e.g. target = "..." or y = df["..."])';
  }

  return result;
}
