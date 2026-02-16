/**
 * Google Drive Operations Manager
 * Handles folder creation, file saving, and duplicate detection
 */

/**
 * Gets or creates a year-based subfolder within the base folder
 * @param {number} year - The year for the subfolder (e.g., 2026)
 * @return {Folder} Google Drive folder object
 * @throws {Error} If base folder is invalid or inaccessible
 */
function getOrCreateYearFolder(year) {
  try {
    // Get base folder
    const baseFolderId = CONFIG.drive.baseFolderId;
    if (!baseFolderId || baseFolderId === 'FOLDER_ID_HERE') {
      throw new Error('Base folder ID not configured. Please set CONFIG.drive.baseFolderId');
    }

    let baseFolder;
    try {
      baseFolder = DriveApp.getFolderById(baseFolderId);
    } catch (error) {
      throw new Error(`Cannot access base folder with ID: ${baseFolderId}. Check permissions and folder ID.`);
    }

    // If year folders are disabled, return base folder
    if (!CONFIG.drive.createYearFolders) {
      return baseFolder;
    }

    // Look for existing year folder
    const yearFolderName = String(year);
    const existingFolders = baseFolder.getFoldersByName(yearFolderName);

    if (existingFolders.hasNext()) {
      return existingFolders.next();
    }

    // Create new year folder
    Logger.log(`[DriveManager] Creating year folder: ${yearFolderName}`);
    const newFolder = baseFolder.createFolder(yearFolderName);
    return newFolder;

  } catch (error) {
    Logger.log(`[DriveManager] Error in getOrCreateYearFolder: ${error.message}`);
    throw error;
  }
}

/**
 * Checks if a file with the given name already exists in the folder
 * @param {Folder} folder - The Google Drive folder to check
 * @param {string} filename - The filename to check for
 * @return {boolean} True if file exists, false otherwise
 */
function checkDuplicateExists(folder, filename) {
  try {
    const files = folder.getFilesByName(filename);
    return files.hasNext();
  } catch (error) {
    Logger.log(`[DriveManager] Error checking for duplicates: ${error.message}`);
    return false; // Assume no duplicate on error
  }
}

/**
 * Saves a file blob to Google Drive
 * @param {Folder} folder - The destination folder
 * @param {Blob} blob - The file blob to save
 * @param {string} filename - The desired filename
 * @return {File} The created Drive file object
 * @throws {Error} If save operation fails
 */
function saveFile(folder, blob, filename) {
  try {
    Logger.log(`[DriveManager] Saving file: ${filename}`);
    const file = folder.createFile(blob);
    file.setName(filename); // Set the custom filename
    Logger.log(`[DriveManager] File saved successfully: ${filename}`);
    return file;

  } catch (error) {
    Logger.log(`[DriveManager] Error saving file ${filename}: ${error.message}`);
    throw error;
  }
}

/**
 * Validates that the base Drive folder exists and is accessible
 * @return {boolean} True if valid, false otherwise
 */
function validateDriveFolder() {
  try {
    const baseFolderId = CONFIG.drive.baseFolderId;

    if (!baseFolderId || baseFolderId === 'FOLDER_ID_HERE') {
      Logger.log('[DriveManager] Base folder ID not configured');
      return false;
    }

    const folder = DriveApp.getFolderById(baseFolderId);
    Logger.log(`[DriveManager] Base folder validated: ${folder.getName()}`);
    return true;

  } catch (error) {
    Logger.log(`[DriveManager] Folder validation failed: ${error.message}`);
    return false;
  }
}

/**
 * Handles duplicate filename based on configured strategy
 * @param {Folder} folder - The destination folder
 * @param {string} filename - The original filename
 * @return {string} Final filename to use (original or modified)
 */
function handleDuplicateFilename(folder, filename) {
  const duplicateStrategy = CONFIG.processing.duplicateStrategy || 'skip';

  if (!checkDuplicateExists(folder, filename)) {
    return filename; // No duplicate, use original
  }

  if (duplicateStrategy === 'skip') {
    Logger.log(`[DriveManager] Duplicate found, skipping: ${filename}`);
    return null; // Signal to skip this file
  }

  if (duplicateStrategy === 'rename') {
    // Find next available number
    const extension = getExtension(filename);
    const baseName = filename.substring(0, filename.length - extension.length);

    let counter = 2;
    let newFilename;
    do {
      newFilename = `${baseName}-${counter}${extension}`;
      counter++;
    } while (checkDuplicateExists(folder, newFilename) && counter < 100);

    if (counter >= 100) {
      Logger.log(`[DriveManager] Too many duplicates for: ${filename}`);
      return null;
    }

    Logger.log(`[DriveManager] Duplicate found, renaming to: ${newFilename}`);
    return newFilename;
  }

  return filename; // Unknown strategy, use original
}
