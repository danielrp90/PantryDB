import pyodbc
import datetime
from Utility import Utilities

class DBConnection:
    def __init__(self):
        utils = Utilities()
        server = utils.get_config("DB","server")
        database = utils.get_config("DB","database")
        uid = utils.get_config("DB","uid")
        drivers = pyodbc.drivers()
        self.cnxn = None
        if drivers:
            driver_name = drivers[0]
            self.conn_string = f"DRIVER={driver_name};SERVER={server};DATABASE={database};UID={uid};Trusted_Connection=Yes"

    def connect(self):
        self.cnxn = pyodbc.connect(self.conn_string)
        return self.cnxn

    def close(self):
        if self.cnxn:
            self.cnxn.close()
            return self.cnxn

class TableTimestamps:
    def __init__(self, db_connection):
        self.db_connection = db_connection

    def read_table(self, table_name):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            SELECT * FROM ListUpdates
            WHERE TableName = ?;
        """, table_name)
        results = cursor.fetchall()
        return results

    def create_table(self, table_name, last_updated):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            INSERT INTO ListUpdates (TableName, LastUpdated)
            VALUES (?, ?);
        """, table_name, last_updated)
        self.db_connection.cnxn.commit()
        return True if cursor.rowcount > 0 else False
    
    def safe_create_table(self, table_name, last_updated):
        if len(self.read_table(table_name)) == 0:
            return self.create_table(table_name, last_updated)
        else:
            return False

    def update_table(self, table_name, last_updated):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            UPDATE ListUpdates
            SET LastUpdated = ?
            WHERE TableName = ?;
        """, last_updated, table_name)
        self.db_connection.cnxn.commit()
        return cursor.rowcount

    def delete_table(self, table_name):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            DELETE FROM ListUpdates
            WHERE TableName = ?;
        """, table_name)
        self.db_connection.cnxn.commit()
        if cursor.rowcount > 0:
            return True
        else:
            return False

    def should_update(self, table_name, given_timestamp):
        result = self.read_table(table_name)
        if result:
            last_updated = result[0][1]
            given_timestamp = datetime.datetime.strptime(given_timestamp, '%Y-%m-%d %H:%M:%S')
            return last_updated < given_timestamp
        else:
            return True
    
    def safe_update_table(self, table_name, last_updated):
        if len(self.read_table(table_name)) == 0:
            return self.create_table(table_name, last_updated)
        else:
            if self.should_update(table_name, last_updated):
                updated = self.update_table(table_name, last_updated)
                updated = True if self.update_table(table_name, last_updated) > 0 else False
                return updated
            else:
                return False

class TableListManager():
    def __init__(self, db_connection, table_name):
        self.db_connection = db_connection
        self.table_name = table_name

    def read_item(self, Simple_ID=None, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=None):
        cursor = self.db_connection.cnxn.cursor()
        params = {
            'Simple_ID': Simple_ID,
            'Product_ID': Product_ID,
            'Category': Category,
            'Description': Description,
            'Price': Price,
            'Size': Size,
            'Stock': Stock,
            'Price_Per_Size': Price_Per_Size,
            'Quantity': Quantity
        }
        for key, value in params.items():
            if value is not None:
                cursor.execute(f"SELECT * FROM {self.table_name} WHERE {key} = ?;", value)
                results = cursor.fetchall()
                return results
        cursor.execute(f"SELECT * FROM {self.table_name};")
        results = cursor.fetchall()
        return results

    def create_item(self, Simple_ID, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=1):
        cursor = self.db_connection.cnxn.cursor()
        columns = ['Simple_ID']
        values = [Simple_ID]
        params = ['?']

        if Product_ID is not None:
            columns.append('Product_ID')
            values.append(Product_ID)
            params.append('?')

        if Category is not None:
            columns.append('Category')
            values.append(Category)
            params.append('?')

        if Description is not None:
            columns.append('Description')
            values.append(Description)
            params.append('?')

        if Price is not None:
            columns.append('Price')
            values.append(Price)
            params.append('?')

        if Size is not None:
            columns.append('Size')
            values.append(Size)
            params.append('?')

        if Stock is not None:
            columns.append('Stock')
            values.append(Stock)
            params.append('?')

        if Price_Per_Size is not None:
            columns.append('Price_Per_Size')
            values.append(Price_Per_Size)
            params.append('?')

        if Quantity != 1:
            columns.append('Quantity')
            values.append(Quantity)
            params.append('?')

        column_str = ', '.join(columns)
        param_str = ', '.join(params)

        cursor.execute(f"""
            INSERT INTO {self.table_name} ({column_str})
            VALUES ({param_str});
        """, *values)

        self.db_connection.cnxn.commit()
        return True if cursor.rowcount > 0 else False

    def update_item(self, Simple_ID, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=None):
        cursor = self.db_connection.cnxn.cursor()
        current_item = self.read_item(Simple_ID)
        current_item = dict(zip([col[0] for col in current_item[0].cursor_description], current_item[0]))
        if Product_ID is None:
            Product_ID = current_item['Product_ID']
        if Category is None:
            Category = str(current_item['Category'])
        if Description is None:
            Description = current_item['Description']
        if Price is None:
            Price = current_item['Price']
        if Size is None:
            Size = current_item['Size']
        if Stock is None:
            Stock = current_item['Stock']
        if Price_Per_Size is None:
            Price_Per_Size = current_item['Price_Per_Size']
        if Quantity is None:
            Quantity = current_item['Quantity']
        try:
            if current_item['Quantity'] <= Quantity:
                Quantity = int(Quantity) + 1
        except:
            Quantity =1
            
        cursor.execute(f"""
            UPDATE {self.table_name}
            SET Product_ID = ?,
                Category = ?,
                Description = ?,
                Price = ?,
                Size = ?,
                Stock = ?,
                Price_Per_Size = ?,
                Quantity = ?
            WHERE Simple_ID = ?;
        """, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity, Simple_ID)

        self.db_connection.cnxn.commit()
        return cursor.rowcount

    def delete_item(self, Simple_ID):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute(f"""
            DELETE FROM {self.table_name}
            WHERE Simple_ID = ?;
        """, Simple_ID)
        self.db_connection.cnxn.commit()
        if cursor.rowcount > 0:
            return True
        else:
            return False

    def safe_delete_item(self, Simple_ID):
        try:
            current_item = self.read_item(Simple_ID)
            current_item = dict(zip([col[0] for col in current_item[0].cursor_description], current_item[0]))

            Quantity = current_item['Quantity']
        except IndexError:
            return True

        if Quantity <= 1:
            return self.delete_item(Simple_ID)
        else:
            return self.update_item(Simple_ID, Quantity=Quantity - 1)

    def safe_insert(self, Simple_ID, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=None):
        existing_item = self.read_item(Simple_ID=Simple_ID)
        if len(existing_item) > 0:
            return self.update_item(Simple_ID, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity)
        else:
            return self.create_item(Simple_ID, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity=1)
        
    def clear_table(self, table_name):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute(f"DELETE FROM {table_name};")
        self.db_connection.cnxn.commit()
        if cursor.rowcount > 0:
            return True
        else:
            return False
    def summarize_table(self):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute(f"SELECT COUNT(*), SUM(Price*Quantity) FROM {self.table_name};")
        result = cursor.fetchone()
        item_count = result[0]
        total_cost = result[1]
        return item_count, total_cost
    
class MealPlannerOptionsManager:
    def __init__(self, db_connection):
        self.db_connection = db_connection
        self.table_name = 'MealPlannerOptions'

    def read_item(self, RecipeID=None, Simple_ID=None, RecipeName=None, URL=None, Score=None, FoundIngredients=None, MissingIngredients=None):
        cursor = self.db_connection.cnxn.cursor()
        params = {
            'RecipeID': RecipeID,
            'Simple_ID': Simple_ID,
            'RecipeName': RecipeName,
            'URL': URL,
            'Score': Score,
            'FoundIngredients': FoundIngredients,
            'MissingIngredients': MissingIngredients
        }
        for key, value in params.items():
            if value is not None:
                cursor.execute(f"SELECT * FROM {self.table_name} WHERE {key} = ?;", value)
                results = cursor.fetchall()
                return results
        cursor.execute(f"SELECT * FROM {self.table_name};")
        results = cursor.fetchall()
        return results

    def create_item(self, Simple_ID, RecipeName, URL, Score, FoundIngredients, MissingIngredients):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            INSERT INTO MealPlannerOptions (Simple_ID, RecipeName, URL, Score, FoundIngredients, MissingIngredients)
            VALUES (?, ?, ?, ?, ?, ?);
        """, Simple_ID, RecipeName, URL, Score, FoundIngredients, MissingIngredients)
        self.db_connection.cnxn.commit()
        return True if cursor.rowcount > 0 else False

    def update_item(self, RecipeID, Simple_ID=None, RecipeName=None, URL=None, Score=None, FoundIngredients=None, MissingIngredients=None):
        cursor = self.db_connection.cnxn.cursor()
        current_recipe = self.read_recipe(RecipeID)
        current_recipe = dict(zip([col[0] for col in current_recipe[0].cursor_description], current_recipe[0]))
        if Simple_ID is None:
            Simple_ID = current_recipe['Simple_ID']
        if RecipeName is None:
            RecipeName = current_recipe['RecipeName']
        if URL is None:
            URL = current_recipe['URL']
        if Score is None:
            Score = current_recipe['Score']
        if FoundIngredients is None:
            FoundIngredients = current_recipe['FoundIngredients']
        if MissingIngredients is None:
            MissingIngredients = current_recipe['MissingIngredients']
        
        cursor.execute("""
            UPDATE MealPlannerOptions
            SET Simple_ID = ?,
                RecipeName = ?,
                URL = ?,
                Score = ?,
                FoundIngredients = ?,
                MissingIngredients = ?
            WHERE RecipeID = ?;
        """, Simple_ID, RecipeName, URL, Score, FoundIngredients, MissingIngredients, RecipeID)

        self.db_connection.cnxn.commit()
        return cursor.rowcount

    def delete_item(self, RecipeID):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            DELETE FROM MealPlannerOptions
            WHERE RecipeID = ?;
        """, RecipeID)
        self.db_connection.cnxn.commit()
        if cursor.rowcount > 0:
            return True
        else:
            return False
        
if __name__ == '__main__':
    db = DBConnection()
    db.connect()
    table_manager = TableListManager(db, 'GroceryList')
    item_count, total_cost = table_manager.summarize_table()
    print(f"Number of items: {item_count}")
    print(f"Total cost: {total_cost}")
    db.close()
