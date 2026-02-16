/**
 * Filename Generation System
 * Generates standardized filenames from email metadata using templates
 */

/**
 * Generates a filename from email metadata using the configured template
 * @param {GmailMessage} message - Gmail message object
 * @param {GmailAttachment} attachment - Attachment object
 * @return {string} Generated filename
 */
function generateFileName(message, attachment) {
  try {
    const template = CONFIG.naming.template;
    const emailDate = message.getDate();
    const subject = message.getSubject() || 'NoSubject';
    const sender = message.getFrom();

    // Extract placeholders from template
    let filename = template;

    // Date placeholders
    filename = filename.replace('{YYYY}', emailDate.getFullYear());
    filename = filename.replace('{MM}', String(emailDate.getMonth() + 1).padStart(2, '0'));
    filename = filename.replace('{DD}', String(emailDate.getDate()).padStart(2, '0'));

    // Sender placeholder
    const senderName = extractSenderName(sender);
    filename = filename.replace('{SENDER}', senderName);

    // Subject placeholder
    const cleanSubject = sanitizeFileName(subject);
    filename = filename.replace('{SUBJECT}', cleanSubject);

    // Get original extension from attachment
    const originalExtension = getExtension(attachment.getName());

    // Remove any extension from template (we'll add the correct one)
    const templateExtension = getExtension(filename);
    if (templateExtension) {
      filename = filename.substring(0, filename.length - templateExtension.length);
    }

    // Sanitize the entire filename
    filename = sanitizeFileName(filename);

    // Add correct extension
    filename = filename + originalExtension;

    // Enforce max length
    const maxLength = CONFIG.naming.maxLength;
    if (filename.length > maxLength) {
      filename = truncateWithExtension(filename, maxLength, originalExtension);
    }

    return filename;

  } catch (error) {
    Logger.log(`[FileNamer] Error generating filename: ${error.message}`);
    // Fallback to attachment's original name
    return attachment.getName();
  }
}

/**
 * Extracts sender name from email address
 * @param {string} emailAddress - Full email address (e.g., "John Doe <john@example.com>")
 * @return {string} Extracted sender name
 */
function extractSenderName(emailAddress) {
  try {
    // Extract email from "Name <email@domain.com>" format
    const emailMatch = emailAddress.match(/<(.+?)>/);
    const email = emailMatch ? emailMatch[1] : emailAddress;

    if (CONFIG.naming.senderDomain) {
      // Extract domain (e.g., "amazon.com" from "noreply@amazon.com")
      const domainMatch = email.match(/@(.+)$/);
      if (domainMatch) {
        return domainMatch[1];
      }
    }

    // Return full email if domain extraction fails or is disabled
    return email;

  } catch (error) {
    Logger.log(`[FileNamer] Error extracting sender name: ${error.message}`);
    return 'UnknownSender';
  }
}

/**
 * Sanitizes a string for use in filenames
 * Removes invalid characters and normalizes whitespace
 * @param {string} str - String to sanitize
 * @return {string} Sanitized string
 */
function sanitizeFileName(str) {
  if (!str) return 'Unnamed';

  const pattern = CONFIG.naming.sanitizePattern;
  return sanitizeString(str, pattern, '-')
    .replace(/\s+/g, '-')  // Replace spaces with hyphens
    .replace(/-+/g, '-')    // Collapse multiple hyphens
    .replace(/^-|-$/g, ''); // Remove leading/trailing hyphens
}
